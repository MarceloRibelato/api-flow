import os
import json
import logging
import re
from typing import List, Dict, Any
from sqlalchemy.orm import Session
from app.services.analysis_service import AnalysisService
from app.models.flow_models import FlowDB
from app.models.agent_models import AgentSettingsDB
from app.services.flow_service import FlowService

logger = logging.getLogger(__name__)

def _robust_json_parse(text: str) -> Any:
    """Parses JSON safely by extracting from markdown blocks, stripping trailing commas, handling Extra Data, and auto-healing truncated JSON."""
    if not text:
        return None
    text = text.strip()
    
    # 1. Try to extract from markdown JSON blocks if present
    blocks = re.findall(r'```(?:json)?\s*([\s\S]*?)\s*```', text, re.IGNORECASE)
    candidates = []
    if blocks:
        candidates.extend([b.strip() for b in blocks if b.strip()])
    
    # Also add the raw text / sliced text as candidate
    start_idx = text.find('[')
    start_obj = text.find('{')
    first_idx = -1
    if start_idx != -1 and (start_obj == -1 or start_idx < start_obj):
        first_idx = start_idx
    elif start_obj != -1:
        first_idx = start_obj
        
    if first_idx != -1:
        candidates.append(text[first_idx:])
    else:
        candidates.append(text)

    def _clean_and_parse_candidate(cand: str) -> Any:
        # Strip trailing markdown if left over
        cand = re.sub(r'\s*```[a-zA-Z]*\s*$', '', cand).strip()
        # Remove single-line and end-of-line comments safely (preserving http:// and https://)
        cand = re.sub(r'(?<!:)\/\/.*$', '', cand, flags=re.MULTILINE)
        # Normalize smart quotes
        cand = cand.replace('“', '"').replace('”', '"').replace('‘', "'").replace('’', "'")
        # Remove trailing commas before closing brackets
        cand = re.sub(r',\s*([\]}])', r'\1', cand)
        # Fix common pythonisms
        cleaned = cand.replace(': True', ': true').replace(': False', ': false').replace(': None', ': null')
        cleaned = cleaned.replace(':True', ': true').replace(':False', ': false').replace(':None', ': null')
        cleaned = cleaned.replace('True', 'true').replace('False', 'false').replace('None', 'null')

        try:
            return json.loads(cleaned)
        except json.JSONDecodeError as e:
            if "Extra data" in str(e) and getattr(e, 'pos', 0) > 0:
                cleaned = cleaned[:e.pos].strip()
                try:
                    return json.loads(cleaned)
                except json.JSONDecodeError:
                    pass

        def heal_json(t: str) -> Any:
            t = re.sub(r',\s*$', '', t)
            t = re.sub(r',\s*([\]}])', r'\1', t)
            try:
                return json.loads(t)
            except json.JSONDecodeError as e:
                if "Extra data" in str(e) and getattr(e, 'pos', 0) > 0:
                    t = t[:e.pos].strip()
                    t = re.sub(r',\s*$', '', t)
                    t = re.sub(r',\s*([\]}])', r'\1', t)
                    try:
                        return json.loads(t)
                    except Exception:
                        pass

            stack = []
            in_string = False
            escape = False
            
            for char in t:
                if escape:
                    escape = False
                    continue
                if char == '\\':
                    escape = True
                    continue
                if char == '"':
                    in_string = not in_string
                    continue
                    
                if not in_string:
                    if char == '{': stack.append('}')
                    elif char == '[': stack.append(']')
                    elif char in ('}', ']'):
                        if stack and stack[-1] == char:
                            stack.pop()
                            
            if in_string:
                t += '"'
                
            while stack:
                t += stack.pop()
                
            t = re.sub(r',\s*([\]}])', r'\1', t)
            try:
                return json.loads(t)
            except json.JSONDecodeError as e:
                if "Extra data" in str(e) and getattr(e, 'pos', 0) > 0:
                    return json.loads(t[:e.pos].strip())
                raise

        # 1. Direct heal attempt
        try:
            return heal_json(cleaned)
        except Exception:
            pass

        # 2. Cutoff fallback: find last comma, }, ], {, or [ and attempt healing
        for cutoff_char in [',', '}', ']', '{', '[']:
            positions = [i for i, ltr in enumerate(cleaned) if ltr == cutoff_char]
            for last_pos in reversed(positions):
                candidate_str = cleaned[:last_pos] if cutoff_char in (',', '}', ']') else cleaned[:last_pos + 1]
                try:
                    return heal_json(candidate_str)
                except Exception:
                    continue

        raise ValueError("Candidate parsing failed")

    for candidate in candidates:
        try:
            return _clean_and_parse_candidate(candidate)
        except Exception:
            continue

    logger.error(f"JSON Parse Error. Raw Text:\n{text}")
    raise ValueError("AI returned invalid JSON for alternatives flow generation.")

class SkillService:
    SKILLS_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "skills")
    _SKILL_ID_RE = re.compile(r"^[A-Za-z0-9_\-]+$")

    @staticmethod
    def get_skill_definition(skill_id: str) -> Dict[str, Any]:
        """Loads a skill definition from its JSON file safely (no path traversal)."""
        if not skill_id or not SkillService._SKILL_ID_RE.fullmatch(skill_id):
            raise ValueError(f"Invalid skill identifier: {skill_id!r}")
        skills_root = os.path.realpath(SkillService.SKILLS_DIR)
        path = os.path.realpath(os.path.join(skills_root, f"{skill_id}.json"))
        if not path.startswith(skills_root + os.sep):
            raise ValueError(f"Invalid skill path traversal attempt: {skill_id!r}")
        if not os.path.exists(path):
            raise FileNotFoundError(f"Skill '{skill_id}' not found.")
        
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
            try:
                return json.loads(content)
            except Exception:
                return _robust_json_parse(content)

    @staticmethod
    def execute_skill(db: Session, user_id: int, skill_id: str, context: Dict[str, Any], flow_id: int = None, chat_history: list = None) -> str:
        # 1. Check AI Configuration
        settings = db.query(AgentSettingsDB).filter(AgentSettingsDB.user_id == user_id).first()
        if not settings:
            try:
                settings = AgentSettingsDB(
                    user_id=user_id,
                    ai_enabled=True,
                    ai_provider="flow_ia",
                    ai_model="qwen2.5:14b-instruct-q4_K_M"
                )
                db.add(settings)
                db.commit()
                db.refresh(settings)
            except Exception as e:
                db.rollback()
                settings = db.query(AgentSettingsDB).filter(AgentSettingsDB.user_id == user_id).first()

        if not settings or not settings.ai_enabled:
            raise ValueError("O assistente de IA está desabilitado nas configurações.")
        
        if not settings.ai_api_key and settings.ai_provider not in ("ollama", "flow_ia"):
            raise ValueError(f"IA habilitada ({settings.ai_provider}), mas nenhuma Chave de API foi configurada.")

        skill_def = SkillService.get_skill_definition(skill_id)
        prompt_template = skill_def.get("prompt", "")
        
        # Populate alias context variables to support all skills
        if "nodes" in context and "cardData" in context and "mapping_context" not in context:
            context["mapping_context"] = json.dumps({"nodes": context["nodes"], "cardData": context["cardData"]})
        if "mapping_context" in context and isinstance(context["mapping_context"], str):
            try:
                parsed_mc = json.loads(context["mapping_context"])
                if isinstance(parsed_mc, dict):
                    if "nodes" not in context and "nodes" in parsed_mc:
                        context["nodes"] = parsed_mc["nodes"]
                    if "cardData" not in context and "cardData" in parsed_mc:
                        context["cardData"] = parsed_mc["cardData"]
                    if "flow_type" not in context and "flow_type" in parsed_mc:
                        context["flow_type"] = parsed_mc["flow_type"]
            except Exception:
                pass

        # Simple template filling
        prompt = prompt_template
        for key, value in context.items():
            placeholder = f"{{{{{key}}}}}"
            if placeholder in prompt:
                # Convert dict/list to JSON string for the prompt
                val_str = json.dumps(value) if isinstance(value, (dict, list)) else str(value)
                prompt = prompt.replace(placeholder, val_str)

        # Clean remaining unreplaced mustache placeholders so LLM doesn't see raw template tags
        prompt = re.sub(r'\{\{\s*\w+\s*\}\}', 'Nenhum insumo adicional fornecido', prompt)

        logger.info(f"🚀 Executing Skill: {skill_id} for User: {user_id}")
        
        try:
            from app.models.user_models import UserDB
            from app.services.audit_service import AuditService
            user = db.query(UserDB).filter(UserDB.id == user_id).first()
            if user:
                AuditService.log_action(
                    db=db,
                    company_id=user.company_id or 1,
                    user=user,
                    action="EXECUTE_AI_SKILL",
                    resource_type="ai_skill",
                    resource_id=skill_id,
                    resource_name=skill_def.get("name") or skill_id,
                    details={"skill_id": skill_id, "flow_id": flow_id}
                )
        except Exception as audit_err:
            logger.warning(f"Erro ao registrar auditoria de skill: {audit_err}")
        
        max_retries = 2
        current_history = chat_history.copy() if chat_history else []
        current_prompt = prompt
        
        for attempt in range(max_retries + 1):
            result = AnalysisService._call_llm(db, user_id, current_prompt, temperature=0.1, flow_id=flow_id, chat_history=current_history, timeout=300)
            
            if not result:
                raise ValueError(f"LLM failed to return a result for skill '{skill_id}'.")
                
            result = result.strip()
            
            # Auto-healing loop: if it looks like a JSON block, validate it
            if "```json" in result.lower() or "```" in result:
                try:
                    # _robust_json_parse will raise an error if syntax is fundamentally broken (e.g., missing bracket)
                    _robust_json_parse(result)
                    return result
                except Exception as e:
                    logger.warning(f"JSON validation failed on attempt {attempt+1}: {e}")
                    if attempt < max_retries:
                        current_history.append({"role": "user", "content": current_prompt})
                        current_history.append({"role": "assistant", "content": result})
                        current_prompt = f"O JSON que você gerou possui um erro de sintaxe estrutural: {str(e)}. Por favor, corrija o JSON, garantindo que todas as chaves e colchetes estejam fechados corretamente, e sem comentários (//). Retorne APENAS o bloco de código JSON válido."
                    else:
                        return result # Return the broken one if out of retries
            else:
                # Not a JSON block response, just return it
                return result
            
        return result

    @staticmethod
    def _prune_flow_for_llm(flow_data: Dict[str, Any]) -> Dict[str, Any]:
        """Prunes unnecessary binary assets, styling, and heavy logs from flow_data before sending to LLM."""
        flow_type = flow_data.get("flow_type") or "api"
        pruned_nodes = []
        for node in flow_data.get("nodes", []):
            if not isinstance(node, dict):
                continue
            data = node.get("data") or {}
            node_type = data.get("nodeType") or flow_type
            p_node_data = {
                "name": data.get("name") or data.get("label") or data.get("title") or str(node.get("id")),
                "nodeType": node_type,
                "isMainFlow": data.get("isMainFlow", False),
            }
            for ctrl_key in ("conditionConfig", "loopConfig", "tryCatchConfig"):
                if data.get(ctrl_key):
                    p_node_data[ctrl_key] = data[ctrl_key]
            p_node = {
                "id": str(node.get("id")),
                "type": node.get("type"),
                "data": p_node_data,
            }
            pruned_nodes.append(p_node)

        pruned_card_data = {}
        for card_id, card in flow_data.get("cardData", {}).items():
            if not isinstance(card, dict):
                continue
            card_type = card.get("nodeType") or flow_type
            p_card = {
                "name": card.get("name"),
                "nodeType": card_type,
                "description": card.get("description")
            }
            for ctrl_key in ("conditionConfig", "loopConfig", "tryCatchConfig"):
                if card.get(ctrl_key):
                    p_card[ctrl_key] = card[ctrl_key]
                elif isinstance(card.get("envData"), dict) and card["envData"].get(f"__{ctrl_key}"):
                    p_card[ctrl_key] = card["envData"][f"__{ctrl_key}"]
            
            # API Calls
            if "apiCalls" in card and isinstance(card["apiCalls"], list):
                pruned_apis = []
                for api in card["apiCalls"]:
                    if isinstance(api, dict):
                        body = api.get("body")
                        if isinstance(body, str) and len(body) > 1000:
                            body = body[:1000] + "...[truncated]"
                        pruned_apis.append({
                            "id": str(api.get("id") or ""),
                            "name": api.get("name") or "API Request",
                            "method": (api.get("method") or "GET").upper(),
                            "url": api.get("url") or "",
                            "body": body,
                            "headers": api.get("headers") or [],
                            "params": api.get("params") or [],
                            "assertions": api.get("assertions") or [],
                            "extracts": api.get("extracts") or []
                        })
                p_card["apiCalls"] = pruned_apis

            # E2E Steps (Mobile / Web)
            e2e_steps = card.get("e2eSteps") or card.get("steps") or card.get("e2e_steps") or []
            if isinstance(e2e_steps, list) and len(e2e_steps) > 0:
                pruned_steps = []
                for step in e2e_steps:
                    if isinstance(step, dict):
                        props = dict(step.get("properties") or {})
                        props.pop("screenshot", None)
                        props.pop("image", None)
                        props.pop("html_snippet", None)
                        if isinstance(props.get("value"), str) and len(props["value"]) > 500:
                            props["value"] = props["value"][:500] + "...[truncated]"
                        action_name = step.get("action") or props.get("action") or step.get("type") or "action"
                        pruned_steps.append({
                            "id": str(step.get("id") or ""),
                            "name": step.get("name") or "Step",
                            "type": step.get("type") or "action",
                            "action": action_name,
                            "properties": props
                        })
                p_card["e2eSteps"] = pruned_steps

            db_queries = card.get("dbQueries") or card.get("db_queries") or card.get("dbSteps")
            if db_queries:
                p_card["dbQueries"] = db_queries

            message_queues = card.get("messageQueues") or card.get("message_queues")
            if message_queues:
                p_card["messageQueues"] = message_queues

            pruned_card_data[str(card_id)] = p_card

        pruned_edges = []
        for edge in flow_data.get("edges", []):
            if not isinstance(edge, dict):
                continue
            p_edge = {
                "id": edge.get("id"),
                "source": edge.get("source"),
                "target": edge.get("target"),
            }
            if edge.get("sourceHandle"):
                p_edge["sourceHandle"] = edge.get("sourceHandle")
            if edge.get("label"):
                p_edge["label"] = edge.get("label")
            pruned_edges.append(p_edge)

        return {
            "flow_type": flow_type,
            "nodes": pruned_nodes,
            "edges": pruned_edges,
            "cardData": pruned_card_data
        }

    @staticmethod
    def build_flow_blueprint(flow_name: str, flow_type: str, pruned_data: Dict[str, Any]) -> Dict[str, Any]:
        """Builds a rich, semantic blueprint representing the flow's goal, topology, and critical touchpoints."""
        nodes = pruned_data.get("nodes", [])
        cards = pruned_data.get("cardData", {})
        node_names = []
        touchpoints = []
        for n in nodes:
            nid = str(n.get("id"))
            c = cards.get(nid, {})
            name = c.get("name") or n.get("data", {}).get("name") or nid
            node_names.append(name)

            if flow_type == "api" and c.get("apiCalls"):
                for api in c["apiCalls"]:
                    m = api.get("method", "GET")
                    u = api.get("url", "")
                    touchpoints.append(f"{m} {u}")
            elif flow_type in ("mobile", "e2e", "web") and c.get("e2eSteps"):
                for st in c["e2eSteps"]:
                    act = st.get("action") or st.get("name")
                    sel = st.get("properties", {}).get("selector") or st.get("properties", {}).get("url") or ""
                    if act:
                        touchpoints.append(f"{act}({sel[:35]})" if sel else act)

        return {
            "goal": f"Automação de testes para o fluxo '{flow_name}' na plataforma {flow_type.upper()}.",
            "platform": flow_type,
            "total_nodes": len(nodes),
            "flow_sequence": " -> ".join(node_names) if node_names else "Sequência padrão",
            "key_touchpoints": touchpoints[:12],
            "logic_summary": f"O fluxo '{flow_name}' ({flow_type}) abrange os passos: {', '.join(node_names[:10]) if node_names else 'Nenhum passo definido'}."
        }

    @staticmethod
    def generate_alternatives_workflow(db: Session, user_id: int, flow_id: int, company_id: int = 1) -> List[Dict[str, Any]]:
        """A specialist workflow that generates technical variations of a test flow in a single LLM call."""
        
        # 1. Load Original Flow Data
        flow = db.query(FlowDB).filter(FlowDB.id == flow_id).first()
        if not flow:
            raise ValueError("Original flow not found.")

        # Load full structure (nodes, edges, cardData)
        flow_data = FlowService.load(db, flow.project_id, company_id, flow.id, flow.flow_type)
        pruned_data = SkillService._prune_flow_for_llm(flow_data)
        
        # 2. Build Python Blueprint
        blueprint = SkillService.build_flow_blueprint(flow.name, flow.flow_type, pruned_data)

        # 3. Load feedback memory (Database-backed multi-tenant persistence)
        feedback_context = "No previous feedback."
        feedback_lines = []
        try:
            from app.models.agent_models import AgentMemoryDB
            memories = db.query(AgentMemoryDB).filter(
                AgentMemoryDB.flow_id == flow_id,
                AgentMemoryDB.role == "feedback_rejected"
            ).order_by(AgentMemoryDB.timestamp.desc()).limit(20).all()
            for idx, m in enumerate(reversed(memories)):
                try:
                    fb_data = json.loads(m.content)
                    feedback_lines.append(f"{idx+1}. REJECTED SUGGESTION: '{fb_data.get('suggestion_name')}' -> REASON: {fb_data.get('reason')}")
                except Exception:
                    pass
        except Exception as db_err:
            logger.error(f"Failed to load DB feedback memory: {db_err}")

        # Fallback to local file for historical compatibility
        if not feedback_lines:
            memory_dir = os.path.join(SkillService.SKILLS_DIR, "memory")
            feedback_file = os.path.join(memory_dir, f"feedback_flow_{flow_id}.json")
            if os.path.exists(feedback_file):
                try:
                    with open(feedback_file, "r", encoding="utf-8") as fb:
                        feedbacks = json.load(fb)
                        if feedbacks:
                            for idx, fb_item in enumerate(feedbacks):
                                feedback_lines.append(f"{idx+1}. REJECTED SUGGESTION: '{fb_item.get('suggestion_name')}' -> REASON: {fb_item.get('reason')}")
                except Exception as e:
                    logger.error(f"Failed to load fallback feedback memory: {e}")

        if feedback_lines:
            feedback_context = "\n".join(feedback_lines)

        # 4. Generate Alternatives (Single Fast LLM Call)
        generation_context = {
            "blueprint": json.dumps(blueprint, ensure_ascii=False),
            "nodes": pruned_data.get("nodes", []),
            "cardData": pruned_data.get("cardData", {}),
            "project_id": flow.project_id,
            "flow_type": flow.flow_type,
            "feedback_context": feedback_context
        }
        
        alternatives_raw = SkillService.execute_skill(db, user_id, "generate_alternatives_skill", generation_context)
        
        try:
            alternatives = _robust_json_parse(alternatives_raw)
            # Ensure it's a list
            if isinstance(alternatives, dict) and "alternatives" in alternatives:
                alternatives = alternatives["alternatives"]
            elif isinstance(alternatives, dict):
                alternatives = [alternatives]

            # Post-process E2E / Mobile alternatives so every suggested card already has the complete runnable step sequence
            if isinstance(alternatives, list) and flow.flow_type in ("mobile", "e2e", "web"):
                try:
                    from app.routes.skill_routes import _find_best_matching_orig_node, _reconstruct_complete_e2e_steps, _normalize_card_data
                    orig_nodes = [
                        n for n in (flow_data.get("nodes") or [])
                        if isinstance(n, dict) and n.get("type", "custom") != "startNode" and n.get("id") != "start"
                    ]
                    orig_edges = flow_data.get("edges") or []
                    orig_cards = flow_data.get("cardData") or {}

                    for alt in alternatives:
                        if not isinstance(alt, dict):
                            continue
                        alt_nodes = alt.get("nodes") or []
                        alt_cards = alt.get("cardData") or {}
                        if not isinstance(alt_cards, dict):
                            alt_cards = {}
                            alt["cardData"] = alt_cards

                        for gn in alt_nodes:
                            if not isinstance(gn, dict):
                                continue
                            gid = str(gn.get("id"))
                            matched_orig = _find_best_matching_orig_node(
                                gn, alt_cards, orig_nodes, scenario_name=alt.get("name", ""), orig_card_data=orig_cards
                            )
                            matched_orig_id = str(matched_orig.get("id")) if matched_orig else None
                            if matched_orig_id:
                                gn.setdefault("data", {})["target_orig_node_id"] = matched_orig_id

                            ai_c = alt_cards.get(gid)
                            if not isinstance(ai_c, dict):
                                ai_c = next(iter(alt_cards.values()), {}) if len(alt_cards) == 1 else {}
                                if not isinstance(ai_c, dict):
                                    ai_c = {}
                                alt_cards[gid] = ai_c

                            g_data = gn.get("data") if isinstance(gn.get("data"), dict) else {}
                            if "e2eSteps" not in ai_c and isinstance(g_data.get("e2eSteps"), list):
                                ai_c["e2eSteps"] = g_data.pop("e2eSteps")

                            orig_c = orig_cards.get(matched_orig_id, {}) if (matched_orig_id and isinstance(orig_cards.get(matched_orig_id), dict)) else {}
                            orig_steps = orig_c.get("e2eSteps") or orig_c.get("steps") or []
                            new_steps = ai_c.get("e2eSteps") or ai_c.get("steps") or []
                            ai_c["e2eSteps"] = _reconstruct_complete_e2e_steps(
                                orig_steps=orig_steps,
                                new_steps=new_steps,
                                flow_type=flow.flow_type,
                                scenario_name=alt.get("name") or ai_c.get("name") or "",
                                matched_orig_id=matched_orig_id,
                                orig_edges_list=orig_edges,
                                orig_card_data=orig_cards,
                            )
                        _normalize_card_data(alt_cards)
                except Exception as post_err:
                    logger.warning(f"Could not post-process alternative steps: {post_err}")

            return alternatives
        except Exception as e:
            logger.error(f"Failed to parse alternatives from generation skill: {e}\nContent: {alternatives_raw}")
            raise ValueError("AI returned invalid JSON for alternatives flow generation.")
