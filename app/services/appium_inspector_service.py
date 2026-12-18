import logging
import json
import xml.etree.ElementTree as ET
import re
from typing import Optional, Dict, Any, List
import time
import redis

from app.services.appium_executor_service import AppiumExecutorService
from app.config import settings

logger = logging.getLogger(__name__)

# Configuração do Redis para estado compartilhado usando settings
redis_client = redis.from_url(settings.REDIS_URL, decode_responses=True)

# Em memória (Cache L1) local do Worker atual
_active_sessions: Dict[str, AppiumExecutorService] = {}
_session_progress: Dict[str, Dict[str, Any]] = {}
_session_last_used: Dict[str, float] = {}

class AppiumInspectorService:
    """
    A persistent session manager that borrows the AppiumExecutorService
    strictly for an interactive visual inspection UI (taking screenshots and parsing DOM).
    """

    def __init__(self):
        pass

    @classmethod
    def _touch_session(cls, session_id: str):
        _session_last_used[session_id] = time.time()

    @classmethod
    def _cleanup_zombie_sessions(cls, ttl_seconds: int = 900):
        now = time.time()
        expired = [sid for sid, ts in list(_session_last_used.items()) if now - ts > ttl_seconds]
        for sid in expired:
            logger.info(f"🧹 [Inspector] Cleaning up idle mobile session {sid} (TTL {ttl_seconds}s)")
            cls.stop_session(sid)

    @classmethod
    def get_screenshot_bytes(cls, session_id: str) -> Optional[bytes]:
        executor = _active_sessions.get(session_id)
        if not executor or not executor._driver:
            return None
        try:
            cls._touch_session(session_id)
            return executor._driver.get_screenshot_as_png()
        except Exception:
            return None

    @classmethod
    def start_session(
        cls,
        session_id: str,
        db,
        product_id: int,
        steps: List[Dict[str, Any]] = None,
        device_id=None,
        environment_id: Optional[int] = None,
        variables: Optional[Dict[str, Any]] = None,
    ) -> dict:
        """Starts a persistent driver session if one does not exist."""
        cls._cleanup_zombie_sessions()
        cls._touch_session(session_id)
        # 1. Verifica cache L1 (Memória local)
        if session_id in _active_sessions:
            logger.info(f"🔍 [Inspector] Session {session_id} is already active locally.")
            existing_exec = _active_sessions[session_id]
            existing_exec._db = db
            snap = cls.get_snapshot(session_id)
            if getattr(existing_exec, "_variables", None):
                snap["extracted"] = {
                    k: (v.get("value", v) if isinstance(v, dict) else v)
                    for k, v in existing_exec._variables.items()
                    if isinstance(k, str)
                }
            return snap
            
        # 2. Verifica cache L2 (Redis) para ver se outro worker já iniciou
        try:
            metadata = redis_client.get(f"appium_session:{session_id}")
            if metadata:
                logger.info(f"🔍 [Inspector] Session {session_id} exists in Redis. Attaching proxy logic here.")
                # TODO: Implement webdriver.Remote override to attach to existing Appium Session ID
                # For now, we will fallback to restarting or using the local active session if available
        except Exception as e:
            logger.warning(f"🔍 [Inspector] Redis fetch failed: {e}")

        logger.info(f"🔍 [Inspector] Starting new session {session_id} for product {product_id}...")
        executor = AppiumExecutorService()
        try:
            # Resolve merged Global + Environment variables and canonical project_id for persistence
            persist_project_id = product_id
            merged_vars = {}
            try:
                from app.services.flow_executor_service import FlowExecutorService
                from app.services.environment_service import EnvironmentService
                from app.models.environment_model import Environment

                if environment_id is not None and db is not None:
                    env_obj = db.query(Environment).filter(Environment.id == environment_id).first()
                    if env_obj and env_obj.project_id:
                        persist_project_id = env_obj.project_id
                elif environment_id is None and persist_project_id and db is not None:
                    envs = EnvironmentService.get_by_project(db, persist_project_id)
                    if envs:
                        environment_id = envs[0].id
                if db is not None and product_id is not None:
                    merged_vars = FlowExecutorService.get_merged_variables(db, product_id, environment_id)
            except Exception as var_init_err:
                logger.warning(f"🔍 [Inspector] Failed loading env variables: {var_init_err}")

            if isinstance(variables, dict):
                for k, v in variables.items():
                    norm_k = str(k).strip().upper()
                    if norm_k:
                        merged_vars[norm_k] = v

            executor.set_variable_context(
                variables=merged_vars,
                db=db,
                product_id=persist_project_id,
                env_id=environment_id,
            )

            executor.start_sync(db=db, product_id=product_id, device_id=device_id)
            _active_sessions[session_id] = executor
            
            # Salva metadados no Redis
            if executor._driver:
                try:
                    meta = {
                        "appium_session_id": executor._driver.session_id,
                        "server_url": executor._settings.get("server_url", "http://localhost:4723"),
                        "product_id": product_id
                    }
                    redis_client.set(f"appium_session:{session_id}", json.dumps(meta), ex=3600)
                except Exception as e:
                    logger.warning(f"🔍 [Inspector] Failed to save session to Redis: {e}")
            
            # If we have steps, try to replay them
            failed_step_index = None
            failed_step_error = None
            session_extracted = {}
            
            if steps:
                total_steps = len(steps)
                for idx, step in enumerate(steps):
                    step_name = step.get("name") or step.get("type") or f"Passo {idx + 1}"
                    node_name = step.get("_sourceNodeName") or step.get("nodeName") or "Nó Atual"
                    _session_progress[session_id] = {
                        "current_index": idx,
                        "total_steps": total_steps,
                        "step_name": step_name,
                        "node_name": node_name,
                        "status": "running"
                    }
                    try:
                        if (step.get("properties") or {}).get("remapOnReach") or step.get("remapOnReach"):
                            logger.info(f"🎯 [Inspector] Remap breakpoint reached at index {idx} ({step_name}). Halting without executing.")
                            _session_progress[session_id] = {
                                "current_index": idx,
                                "total_steps": total_steps,
                                "step_name": step_name,
                                "node_name": node_name,
                                "status": "paused",
                                "remap_requested": True
                            }
                            snapshot = cls.get_snapshot(session_id)
                            snapshot["paused_step_index"] = idx
                            snapshot["is_paused"] = True
                            snapshot["remap_requested"] = True
                            if session_extracted:
                                snapshot["extracted"] = session_extracted
                            return snapshot

                        logger.info(f"🔍 [Inspector] Replaying step {idx + 1}/{total_steps} ({node_name} - {step_name}): {step}")
                        result = executor.execute_step_sync(step, db=db)
                        if result.get("status", 500) >= 400:
                            raise Exception(result.get("text", "Unknown Appium Execution Error"))
                        if isinstance(result.get("extracted"), dict) and result["extracted"]:
                            session_extracted.update(result["extracted"])
                        
                        if result.get("warning"):
                            logger.warning(f"⚠️ [Inspector] Step {idx + 1} Warning: {result.get('warning')}")
                            _session_progress[session_id]["warning"] = result.get("warning")
                        else:
                            _session_progress[session_id]["warning"] = None

                        time.sleep(1.0)
                    except Exception as e:
                        logger.error(f"🔍 [Inspector] Replay failed at step {idx}: {e}")
                        failed_step_index = idx
                        failed_step_error = str(e)
                        _session_progress[session_id] = {
                            "current_index": idx,
                            "total_steps": total_steps,
                            "step_name": step_name,
                            "node_name": node_name,
                            "error": str(e),
                            "status": "failed"
                        }
                        break
            
            _session_progress[session_id] = {
                "current_index": failed_step_index if failed_step_index is not None else (len(steps) if steps else 0),
                "total_steps": len(steps) if steps else 0,
                "status": "completed" if failed_step_index is None else "failed",
                "failed_step_index": failed_step_index,
                "failed_step_error": failed_step_error,
                "error": failed_step_error
            }
                        
            snapshot = cls.get_snapshot(session_id)
            if failed_step_index is not None:
                snapshot["failed_step_index"] = failed_step_index
                snapshot["failed_step_error"] = failed_step_error
            if session_extracted:
                snapshot["extracted"] = session_extracted
            
            return snapshot
        except Exception as e:
            logger.error(f"🔍 [Inspector] Failed to start session: {e}")
            if session_id in _session_progress:
                _session_progress[session_id]["status"] = "failed"
            # Ensure we clean up if start fails
            if executor._driver:
                executor.close_sync()
            raise e

    @classmethod
    def get_progress(cls, session_id: str) -> dict:
        return _session_progress.get(session_id, {"status": "idle", "current_index": 0, "total_steps": 0})

    @classmethod
    def stop_session(cls, session_id: str):
        _session_last_used.pop(session_id, None)
        if session_id in _session_progress:
            del _session_progress[session_id]
        if session_id in _active_sessions:
            logger.info(f"🔍 [Inspector] Stopping session {session_id}.")
            try:
                _active_sessions[session_id].close_sync()
            except Exception as e:
                logger.warning(f"🔍 [Inspector] Error while closing session: {e}")
            del _active_sessions[session_id]
            
        # Limpa do Redis
        try:
            redis_client.delete(f"appium_session:{session_id}")
        except Exception: pass

    @classmethod
    def get_snapshot(cls, session_id: str, skip_tree: bool = False) -> dict:
        """Takes a base64 screenshot and retrieves current DOM tree parsed into JSON."""
        executor = _active_sessions.get(session_id)
        if not executor or not executor._driver:
            raise ValueError(f"Session {session_id} not found or driver disposed.")
        cls._touch_session(session_id)
        
        driver = executor._driver
        try:
            b64_image = driver.get_screenshot_as_base64()
            parsed_tree = [] if skip_tree else cls._parse_page_source(driver.page_source)
            window_size = driver.get_window_size()
            
            return {
                "image_b64": b64_image,
                "tree": parsed_tree,
                "window": {
                    "width": window_size["width"],
                    "height": window_size["height"]
                }
            }
        except Exception as e:
            logger.error(f"🔍 [Inspector] Error getting snapshot: {e}")
            raise e

    @classmethod
    def interact(cls, session_id: str, action: dict, db=None, skip_tree: bool = False) -> dict:
        """
        Executes a direct Appium action and returns the new snapshot.
        action struct: { "type": "tap", "properties": {"selector": "..."} }
        """
        executor = _active_sessions.get(session_id)
        if not executor or not executor._driver:
            raise ValueError(f"Session {session_id} not found or driver disposed.")
        cls._touch_session(session_id)

        try:
            logger.info(f"🔍 [Inspector] Interactive Execution: {action}")
            executor._db = db
            if isinstance(action.get("variables"), dict) and action["variables"]:
                executor.set_variable_context(variables={
                    **(getattr(executor, "_variables", None) or {}),
                    **{str(k).strip().upper(): v for k, v in action["variables"].items()}
                }, db=db)

            # Borrow execute_step_sync from executor
            result = executor.execute_step_sync(action, db=db)
            if result.get("status", 500) >= 400:
                raise Exception(result.get("text", "Unknown Appium Execution Error"))
            
            # Sleep briefly to let animations settle
            time.sleep(0.4 if skip_tree else 0.8)
            
            snapshot = cls.get_snapshot(session_id, skip_tree=skip_tree)
            if isinstance(result.get("extracted"), dict) and result["extracted"]:
                snapshot["extracted"] = result["extracted"]
            elif result.get("extracted_value") is not None:
                snapshot["extracted_value"] = result["extracted_value"]
            if result.get("api_result"):
                snapshot["api_result"] = result["api_result"]
            return snapshot
        except Exception as e:
            logger.error(f"🔍 [Inspector] Interaction failed: {e}")
            raise e

    @classmethod
    def test_selector(cls, session_id: str, selector: str) -> dict:
        """
        Tests a selector against the current screen and returns the number of matches.
        Returns the bounds of the first element if found.
        """
        executor = _active_sessions.get(session_id)
        if not executor:
            logger.warning(f"🔍 [Inspector] Session {session_id} not found in active list.")
            raise ValueError(f"Session {session_id} not found or driver disposed.")
        
        if not executor._driver:
            logger.warning(f"🔍 [Inspector] Driver for session {session_id} is null.")
            raise ValueError(f"Driver for session {session_id} is null.")
        
        try:
            logger.info(f"🔍 [Inspector] Testing selector: {selector} (Session: {session_id})")
            els = executor._find_elements(selector, timeout_ms=3000)
            
            if not els:
                logger.info(f"🔍 [Inspector] Selector '{selector}' NOT FOUND.")
                return {"found": False, "count": 0, "message": "Element not found"}
            
            logger.info(f"🔍 [Inspector] Selector '{selector}' FOUND {len(els)} matches.")
            first_el = els[0]
            loc = first_el.location
            size = first_el.size
            boxes = []
            for el in els[:10]:
                try:
                    el_loc = el.location
                    el_size = el.size
                    boxes.append({
                        "x": el_loc["x"],
                        "y": el_loc["y"],
                        "width": el_size["width"],
                        "height": el_size["height"]
                    })
                except Exception:
                    pass
            
            return {
                "found": True,
                "count": len(els),
                "bounds": {
                    "x": loc['x'],
                    "y": loc['y'],
                    "width": size['width'],
                    "height": size['height']
                },
                "boxes": boxes
            }
        except Exception as e:
            logger.error(f"🔍 [Inspector] Selector test failed: {e}", exc_info=True)
            return {"found": False, "count": 0, "message": str(e)}

    @classmethod
    def _parse_page_source(cls, xml_str: str) -> List[dict]:
        """
        Converts Appium XML page source into a flat list of node dictionaries with bounding boxes.
        Only keeps nodes with valid bounds.
        """
        result_nodes = []
        try:
            root = ET.fromstring(xml_str)
            
            # recursive traversal
            def traverse(element):
                bounds_str = element.attrib.get("bounds", "")
                
                # Match bounds format: [0,0][1440,2960]
                match = re.match(r'\[(\d+),(\d+)\]\[(\d+),(\d+)\]', bounds_str)
                if match:
                    x1, y1, x2, y2 = map(int, match.groups())
                    width = x2 - x1
                    height = y2 - y1
                    
                    if width > 0 and height > 0:
                        node_data = {
                            "class": element.attrib.get("class", ""),
                            "text": element.attrib.get("text", ""),
                            "resource_id": element.attrib.get("resource-id", ""),
                            "content_desc": element.attrib.get("content-desc", ""),
                            "hint": element.attrib.get("hint", ""),
                            # Universal Support (iOS / Hybrid)
                            "name": element.attrib.get("name", ""),
                            "label": element.attrib.get("label", ""),
                            "value": element.attrib.get("value", ""),
                            "placeholder": element.attrib.get("placeholder", ""),
                            # Properties
                            "checkable": element.attrib.get("checkable", "false") == "true",
                            "checked": element.attrib.get("checked", "false") == "true",
                            "clickable": element.attrib.get("clickable", "false") == "true",
                            "focusable": element.attrib.get("focusable", "false") == "true",
                            "focused": element.attrib.get("focused", "false") == "true",
                            "scrollable": element.attrib.get("scrollable", "false") == "true",
                            "long_clickable": element.attrib.get("long-clickable", "false") == "true",
                            "enabled": element.attrib.get("enabled", "true") == "true",
                            "index": element.attrib.get("index", "0"),
                            "bounds": {
                                "x": x1,
                                "y": y1,
                                "width": width,
                                "height": height
                            }
                        }
                        result_nodes.append(node_data)
                
                for child in element:
                    traverse(child)

            traverse(root)
            
            # Group 3: Melhoria de Precisão de Clique (Painter's Algorithm)
            # Ordenamos por área DECRESCENTE para que os elementos maiores fiquem embaixo (primeiros no array)
            # e os menores (mais específicos) fiquem em cima (últimos no array), recebendo o clique primeiro.
            result_nodes.sort(key=lambda n: n["bounds"]["width"] * n["bounds"]["height"], reverse=True)
            
            return result_nodes
        except Exception as e:
            logger.error(f"🔍 [Inspector] XML Parse failed: {e}")
            return []

    @staticmethod
    def _xpath_literal(value: str) -> str:
        """Return a quote-safe XPath string literal."""
        if "'" not in value:
            return f"'{value}'"
        if '"' not in value:
            return f'"{value}"'
        parts = value.split("'")
        return "concat(" + ", \"'\", ".join(f"'{p}'" for p in parts) + ")"

    @classmethod
    def generate_selectors_for_element(cls, session_id: str, lws_id: str = None, text: str = None) -> dict:
        """
        Generates prioritized, quote-safe mobile selector candidates for an inspected element,
        ordering native unique identifiers ahead of text/heuristic fallbacks.
        """
        snapshot = cls.get_snapshot(session_id)
        tree = snapshot.get("tree", [])
        
        target_node = None
        
        # Approximate matching to find the node
        if lws_id:
            target_node = next((n for n in tree if str(id(n)) == str(lws_id) or (n.get("bounds") and f"{n['bounds']['x']}_{n['bounds']['y']}" == lws_id)), None)
            
        if not target_node and text:
            candidates = [n for n in tree if text.lower() in (n.get("text") or "").lower() or text.lower() in (n.get("content_desc") or "").lower()]
            if candidates:
                target_node = candidates[0]
                
        if not target_node:
            return {"success": False, "error": "Element not found on current screen."}
            
        selectors = []
        seen_values = set()

        def add_candidate(val: str, strategy: str, stability: str, priority: int):
            if not val or val in seen_values:
                return
            seen_values.add(val)
            selectors.append({
                "value": val,
                "strategy": strategy,
                "stability": stability,
                "priority": priority,
                "count": 1,
            })

        text_val = (target_node.get("text") or "").strip()
        desc_val = (target_node.get("content_desc") or "").strip()
        res_val = (target_node.get("resource_id") or "").strip()
        name_val = (target_node.get("name") or "").strip()
        label_val = (target_node.get("label") or "").strip()
        hint_val = (target_node.get("hint") or "").strip()
        placeholder_val = (target_node.get("placeholder") or "").strip()
        cls_name = (target_node.get("class") or "*").strip() or "*"

        # Sanitize accessibility tab index suffixes (e.g. "Guia 1 de 2", "Tab 2 of 4") universally
        import re
        desc_no_tab = re.sub(r'Guia \d+ de \d+|Tab \d+ of \d+', '', desc_val, flags=re.IGNORECASE).strip() if desc_val else ""
        text_no_tab = re.sub(r'Guia \d+ de \d+|Tab \d+ of \d+', '', text_val, flags=re.IGNORECASE).strip() if text_val else ""

        desc_first_line = " ".join(desc_no_tab.splitlines()[0].split()) if desc_no_tab else ""
        desc_clean = " ".join(desc_no_tab.split()) if desc_no_tab else ""
        text_first_line = " ".join(text_no_tab.splitlines()[0].split()) if text_no_tab else ""
        text_clean = " ".join(text_no_tab.split()) if text_no_tab else ""

        # 1. Native Unique Identifiers (Highest Stability)
        if res_val:
            add_candidate(f"id={res_val}", "id", "high", 1)
            add_candidate(f"//*[@resource-id={cls._xpath_literal(res_val)}]", "xpath", "high", 1)
        if desc_clean and len(desc_clean) < 60:
            add_candidate(f"accessibility_id={desc_clean}", "accessibility_id", "high", 1)
            add_candidate(f"//*[@content-desc={cls._xpath_literal(desc_clean)}]", "xpath", "high", 1)
        elif desc_first_line and len(desc_first_line) < 60:
            add_candidate(f"accessibility_id={desc_first_line}", "accessibility_id", "high", 1)
        if name_val and name_val != text_clean:
            add_candidate(f"accessibility_id={name_val}", "accessibility_id", "high", 1)

        # 2. Exact Input Hints / Placeholders & Exact Text (Medium Stability)
        if hint_val:
            add_candidate(f"//{cls_name}[@hint={cls._xpath_literal(hint_val)}]", "xpath", "medium", 2)
        if placeholder_val:
            add_candidate(f"//{cls_name}[@placeholder={cls._xpath_literal(placeholder_val)}]", "xpath", "medium", 2)
        if text_clean and len(text_clean) < 80:
            add_candidate(f"//{cls_name}[@text={cls._xpath_literal(text_clean)}]", "xpath", "medium", 2)
        if label_val and label_val != text_clean:
            add_candidate(f"//*[@label={cls._xpath_literal(label_val)}]", "xpath", "medium", 2)

        # 3. Multiline / Compound Accessibility & Action Keyword Heuristics (Fallback)
        desc_lines = [l.strip() for l in desc_val.splitlines() if l.strip()] if desc_val else []
        text_lines = [l.strip() for l in text_val.splitlines() if l.strip()] if text_val else []

        if desc_first_line and '\n' in desc_val:
            add_candidate(f"//*[contains(@content-desc, {cls._xpath_literal(desc_first_line)})]", "xpath", "medium", 3)
        if text_first_line and '\n' in text_val:
            add_candidate(f"//*[contains(@text, {cls._xpath_literal(text_first_line)})]", "xpath", "medium", 3)

        if len(text_lines) > 1:
            last_text = " ".join(text_lines[-1].split())
            if last_text and len(last_text) < 40:
                add_candidate(f"//*[contains(@text, {cls._xpath_literal(last_text)})]", "xpath", "medium", 3)
        elif text_clean and len(text_clean.split()) > 3:
            last_words = " ".join(text_clean.split()[-2:])
            if len(last_words) < 30:
                add_candidate(f"//*[contains(@text, {cls._xpath_literal(last_words)})]", "xpath", "low", 4)

        if len(desc_lines) > 1:
            last_desc = " ".join(desc_lines[-1].split())
            if last_desc and len(last_desc) < 40:
                add_candidate(f"//*[contains(@content-desc, {cls._xpath_literal(last_desc)})]", "xpath", "medium", 3)
                add_candidate(f"accessibility_id={last_desc}", "accessibility_id", "medium", 3)
        elif desc_clean and len(desc_clean.split()) > 3:
            last_words = " ".join(desc_clean.split()[-2:])
            if len(last_words) < 30:
                add_candidate(f"//*[contains(@content-desc, {cls._xpath_literal(last_words)})]", "xpath", "low", 4)

        full_clean = f"{desc_clean} {text_clean}".strip()
        action_match = re.search(r'(btn_[a-zA-Z0-9_]+|confirm[a-zA-Z]*|salvar|continuar|avançar|ok[,\s]*entendi|ok|entendi|fechar|cancelar|sim|não|voltar|abastecer|bomba[^\n]*)', full_clean, flags=re.IGNORECASE)
        if action_match:
            act_kw = action_match.group(1).strip()
            if len(act_kw) >= 2:
                kw_lit = cls._xpath_literal(act_kw.lower())
                add_candidate(f"//*[contains(translate(@text, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), {kw_lit})]", "xpath", "low", 4)
                add_candidate(f"//*[contains(translate(@content-desc, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), {kw_lit})]", "xpath", "low", 4)

        val_to_use = text_clean or desc_clean or res_val or name_val or label_val
        if val_to_use:
            val_lit = cls._xpath_literal(val_to_use)
            uni_xpath = f"//*[@resource-id={val_lit} or @name={val_lit} or @label={val_lit} or @text={val_lit} or @content-desc={val_lit}]"
            add_candidate(uni_xpath, "xpath", "medium", 3)

        if not selectors:
            add_candidate(f"//{cls_name}", "xpath", "low", 5)

        # Validate real match counts against live driver (cap at first 8 candidates for speed)
        executor = _active_sessions.get(session_id)
        if executor and executor._driver:
            target_bounds = target_node.get("bounds") or {}
            for sel in selectors[:8]:
                try:
                    matches = executor._find_elements(sel["value"], timeout_ms=400)
                    sel["count"] = len(matches) if matches is not None else 0
                    # If ambiguous XPath, try generating a positional disambiguation (xpath)[idx]
                    if sel["count"] > 1 and sel["strategy"] == "xpath" and not sel["value"].startswith("("):
                        matched_idx = None
                        for idx, m in enumerate(matches, start=1):
                            try:
                                loc = m.location
                                if abs(loc.get("x", -999) - target_bounds.get("x", 0)) <= 4 and abs(loc.get("y", -999) - target_bounds.get("y", 0)) <= 4:
                                    matched_idx = idx
                                    break
                            except Exception:
                                continue
                        if matched_idx is not None:
                            pos_xpath = f"({sel['value']})[{matched_idx}]"
                            add_candidate(pos_xpath, "xpath", "medium", sel["priority"] + 1)
                except Exception:
                    pass
            selectors.sort(key=lambda s: (
                0 if s.get("count") == 1 else (1 if (s.get("count") or 0) > 1 else 2),
                s.get("priority", 5),
            ))
        else:
            selectors.sort(key=lambda s: s.get("priority", 5))
            
        return {"success": True, "selectors": selectors}

    @classmethod
    def ai_analyze_full_tree_and_correct(cls, session_id: str, failed_step: dict, db=None) -> dict:
        """
        Analyzes the full mobile DOM tree (xml_source and node list) using AI / heuristic matching
        and returns the best matching component and selector candidates.
        """
        executor = _active_sessions.get(session_id)
        if not executor or not executor._driver:
            raise ValueError(f"Session {session_id} not found or driver disposed.")

        try:
            snapshot = cls.get_snapshot(session_id)
            tree = snapshot.get("tree", [])
            
            step_type = (failed_step.get("type") or "tap").lower()
            props = failed_step.get("properties", {})
            step_name = (failed_step.get("name") or "").strip()
            old_selector = (props.get("selector") or "").strip()
            expected_val = str(props.get("value") or "").strip()

            target_candidates = []
            search_tokens = [t.lower() for t in [step_name, expected_val, old_selector] if t]

            for node in tree:
                score = 0
                n_text = (node.get("text") or "").strip()
                n_desc = (node.get("content_desc") or "").strip()
                n_res = (node.get("resource_id") or "").strip()
                n_cls = (node.get("class") or "").strip()
                n_hint = (node.get("hint") or "").strip()

                # Class & interactive role boost
                n_cls_lower = n_cls.lower()
                if step_type in ("type", "fill"):
                    if "edittext" in n_cls_lower or "textfield" in n_cls_lower or node.get("focusable") is True:
                        score += 5
                elif step_type in ("tap", "click"):
                    if any(c in n_cls_lower for c in ["button", "imagebutton", "textview", "clickable", "touchable"]):
                        score += 4

                # Compare token matches (including hint/placeholder)
                for tok in search_tokens:
                    if tok:
                        if tok in n_text.lower() or tok in n_desc.lower() or tok in n_res.lower() or tok in n_hint.lower():
                            score += 8
                        elif (n_text and tok in n_text.lower()) or (n_desc and tok in n_desc.lower()) or (n_hint and tok in n_hint.lower()):
                            score += 5

                # Old selector exact match bonus
                if old_selector:
                    clean_old = old_selector.replace("id=", "").replace("accessibility_id=", "")
                    if clean_old in n_res or clean_old in n_desc:
                        score += 6

                if score > 0:
                    target_candidates.append({"node": node, "score": score})

            target_candidates.sort(key=lambda c: c["score"], reverse=True)
            top_score = target_candidates[0]["score"] if target_candidates else 0
            best = target_candidates[0]["node"] if target_candidates else None

            # Real LLM fallback when heuristic score is low/ambiguous and db is available
            if (not best or top_score < 15) and db is not None and tree:
                try:
                    from app.services.analysis_service import AnalysisService
                    compact_tree = [
                        {
                            "idx": idx,
                            "class": n.get("class"),
                            "text": n.get("text"),
                            "content_desc": n.get("content_desc"),
                            "resource_id": n.get("resource_id"),
                            "hint": n.get("hint"),
                            "clickable": n.get("clickable"),
                        }
                        for idx, n in enumerate(tree[:80])
                        if n.get("text") or n.get("content_desc") or n.get("resource_id") or n.get("hint") or n.get("clickable")
                    ]
                    prompt = (
                        f"You are a mobile QA automation expert. A mobile step failed.\n"
                        f"Failed step: type={step_type}, name='{step_name}', old_selector='{old_selector}', value='{expected_val}'.\n"
                        f"Select the best matching node index `idx` from this UI tree JSON:\n"
                        f"{json.dumps(compact_tree, ensure_ascii=False)}\n"
                        f"Respond ONLY with JSON: {{\"idx\": <int or null>}}"
                    )
                    llm_raw = AnalysisService._call_llm(db, prompt)
                    if llm_raw:
                        match_json = re.search(r'\{[^}]*"idx"\s*:\s*(\d+)[^}]*\}', str(llm_raw))
                        if match_json:
                            llm_idx = int(match_json.group(1))
                            if 0 <= llm_idx < len(tree):
                                best = tree[llm_idx]
                except Exception as llm_err:
                    logger.warning(f"LLM fallback in mobile ai_analyze_full_tree_and_correct failed: {llm_err}")

            if not best and tree:
                best = tree[0]

            if not best:
                return {"success": False, "error": "Unable to analyze DOM tree for correction."}

            # Generate resilient selectors for the best matching node
            res_val = (best.get("resource_id") or "").strip()
            desc_val = (best.get("content_desc") or "").strip()
            text_val = (best.get("text") or "").strip()
            hint_val = (best.get("hint") or "").strip()
            cls_val = best.get("class", "*")

            desc_first = " ".join(desc_val.splitlines()[0].split()) if desc_val else ""
            desc_clean = " ".join(desc_val.split()) if desc_val else ""
            text_first = " ".join(text_val.splitlines()[0].split()) if text_val else ""
            text_clean = " ".join(text_val.split()) if text_val else ""

            selectors = []
            if res_val:
                selectors.append({"value": f"id={res_val}", "strategy": "id", "count": 1})
                selectors.append({"value": f"//*[@resource-id='{res_val}']", "strategy": "xpath", "count": 1})
            if desc_first:
                selectors.append({"value": f"accessibility_id={desc_first}", "strategy": "accessibility_id", "count": 1})
                if '\n' in desc_val:
                    selectors.append({"value": f"//*[contains(@content-desc, '{desc_first}')]", "strategy": "xpath", "count": 1})
                else:
                    selectors.append({"value": f"//*[@content-desc='{desc_clean}']", "strategy": "xpath", "count": 1})
            if text_first:
                if '\n' in text_val:
                    selectors.append({"value": f"//*[contains(@text, '{text_first}')]", "strategy": "xpath", "count": 1})
                else:
                    selectors.append({"value": f"//*[@text='{text_clean}']", "strategy": "xpath", "count": 1})
            if hint_val and not res_val:
                selectors.append({"value": f"//*[@hint='{hint_val}']", "strategy": "xpath", "count": 1})

            if not selectors:
                selectors.append({"value": f"//{cls_val}", "strategy": "xpath", "count": 1})

            best_selector = selectors[0]["value"] if selectors else f"//{cls_val}"

            return {
                "success": True,
                "suggested_selector": best_selector,
                "selectors": selectors,
                "matched_node": best
            }
        except Exception as e:
            logger.error(f"AI Full Tree Analysis failed: {e}", exc_info=True)
            return {"success": False, "error": str(e)}
