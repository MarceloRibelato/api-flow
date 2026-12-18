import copy
import concurrent.futures
import asyncio
import json
import logging
import os
import re
import time
import threading
import uuid
from datetime import datetime
from typing import List, Optional

import requests
from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal
from app.models.feature_models import FeatureModel
from app.models.flow_models import FlowDB
from app.schemas.history_schemas import ExecutionHistoryCreate
from app.schemas.variable_schemas import VariableCreate
if os.getenv("FLOW_HOT_RELOAD_SERVICES", "false").lower() == "true":
    import importlib as _importlib
    import sys as _sys
    for _submod in ('app.services.url_utils', 'app.services.history_service', 'app.services.feature_service', 'app.services.flow_service', 'app.services.audit_service'):
        if _submod in _sys.modules:
            try:
                _importlib.reload(_sys.modules[_submod])
            except Exception:
                pass

from app.services.flow_service import FlowService
from app.services.history_service import HistoryService
from app.services.variable_service import VariableService
from app.services.variable_resolver import replace_vars as _replace_vars
from app.services.assertion_engine import evaluate_all_assertions
from app.services.extraction_engine import process_extractions
from app.services.url_utils import (
    sanitize_url_for_docker as _sanitize_url,
    rewrite_loopback_for_proxy,
    is_blocked_domain as _is_blocked_domain,
    ensure_absolute_url,
    ensure_protocol,
)

logger = logging.getLogger(__name__)

class FlowExecutorService:
    # ── Delegating wrappers for backward compatibility ──
    @staticmethod
    def replace_vars(text, variables):
        return _replace_vars(text, variables)

    @staticmethod
    def sanitize_url_for_docker(url: str) -> str:
        return _sanitize_url(url)

    @staticmethod
    def is_blocked_domain(url: str) -> bool:
        return _is_blocked_domain(url)

    @staticmethod
    def _get_exec_redis_client():
        import redis as _redis
        from app.config import settings as _settings
        return _redis.from_url(
            _settings.REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=0.5,
            socket_timeout=0.5,
        )

    @staticmethod
    def _is_execution_cancelled(schedule_id: int = None) -> bool:
        """Check Redis cancellation flag for a running schedule."""
        if not schedule_id:
            return False
        try:
            _rc = FlowExecutorService._get_exec_redis_client()
            return bool(_rc.get(f"exec_cancel:{schedule_id}"))
        except Exception:
            return False

    @staticmethod
    def set_pause_on_if_flag(schedule_id: Optional[int], enabled: bool) -> None:
        if not schedule_id:
            return
        try:
            _rc = FlowExecutorService._get_exec_redis_client()
            key = f"exec_pause_on_if:{schedule_id}"
            if enabled:
                _rc.set(key, "1", ex=3600)
            else:
                _rc.delete(key)
        except Exception as err:
            logger.debug(f"Pause-on-IF flag warning for schedule {schedule_id}: {err}")

    @staticmethod
    def is_pause_on_if_enabled(schedule_id: Optional[int]) -> bool:
        if not schedule_id:
            return False
        try:
            _rc = FlowExecutorService._get_exec_redis_client()
            return bool(_rc.get(f"exec_pause_on_if:{schedule_id}"))
        except Exception:
            return False

    @staticmethod
    def set_if_pause_state(schedule_id: Optional[int], state_dict: dict) -> None:
        if not schedule_id or not isinstance(state_dict, dict):
            return
        try:
            _rc = FlowExecutorService._get_exec_redis_client()
            _rc.set(f"exec_if_pause:{schedule_id}", json.dumps(state_dict, ensure_ascii=False, default=str), ex=600)
        except Exception as err:
            logger.debug(f"Set IF pause state warning for schedule {schedule_id}: {err}")

    @staticmethod
    def get_if_pause_state(schedule_id: Optional[int]) -> Optional[dict]:
        if not schedule_id:
            return None
        try:
            _rc = FlowExecutorService._get_exec_redis_client()
            raw = _rc.get(f"exec_if_pause:{schedule_id}")
            if not raw:
                return None
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None

    @staticmethod
    def clear_if_pause_state(schedule_id: Optional[int]) -> None:
        if not schedule_id:
            return
        try:
            _rc = FlowExecutorService._get_exec_redis_client()
            _rc.delete(f"exec_if_pause:{schedule_id}", f"exec_if_cmd:{schedule_id}")
        except Exception as err:
            logger.debug(f"Clear IF pause state warning for schedule {schedule_id}: {err}")

    @staticmethod
    def push_if_command(schedule_id: Optional[int], cmd_dict: dict) -> None:
        if not schedule_id or not isinstance(cmd_dict, dict):
            return
        try:
            _rc = FlowExecutorService._get_exec_redis_client()
            _rc.set(f"exec_if_cmd:{schedule_id}", json.dumps(cmd_dict, ensure_ascii=False, default=str), ex=300)
        except Exception as err:
            logger.warning(f"Push IF command warning for schedule {schedule_id}: {err}")

    @staticmethod
    def pop_if_command(schedule_id: Optional[int]) -> Optional[dict]:
        if not schedule_id:
            return None
        try:
            _rc = FlowExecutorService._get_exec_redis_client()
            key = f"exec_if_cmd:{schedule_id}"
            raw = _rc.get(key)
            if not raw:
                return None
            _rc.delete(key)
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None

    @staticmethod
    def _unwrap_var_entry(entry):
        if isinstance(entry, dict) and 'value' in entry:
            return entry.get('value')
        return entry

    @staticmethod
    def _resolve_condition_config(cond_meta: dict, cond_card: dict) -> dict:
        candidates = [
            cond_card.get('conditionConfig') if isinstance(cond_card, dict) else None,
            (cond_card.get('envData') or {}).get('__conditionConfig') if isinstance(cond_card, dict) else None,
            cond_meta.get('conditionConfig') if isinstance(cond_meta, dict) else None,
        ]
        dict_candidates = [c for c in candidates if isinstance(c, dict)]
        if not dict_candidates:
            return {}
        chosen = next((c for c in dict_candidates if str(c.get('target') or '').strip()), None) or next((c for c in dict_candidates if c), {})
        merged = dict(chosen)
        if any(bool(c.get('pauseForValidation')) for c in dict_candidates):
            merged['pauseForValidation'] = True
        return merged

    @staticmethod
    def _mark_node_active(
        schedule_id: Optional[int],
        node_id: Optional[str],
        replace_node_id: Optional[str] = None,
    ) -> None:
        """Publish currently executing node ID in Redis for live canvas highlight."""
        if not schedule_id or not node_id:
            return
        try:
            _rc = FlowExecutorService._get_exec_redis_client()
            key = f"exec_active_nodes:{schedule_id}"
            pipe = _rc.pipeline()
            if replace_node_id and str(replace_node_id) != str(node_id):
                pipe.srem(key, str(replace_node_id))
            pipe.sadd(key, str(node_id))
            pipe.expire(key, 600)
            pipe.execute()
        except Exception as err:
            logger.debug(f"Active node mark warning for schedule {schedule_id}: {err}")

    @staticmethod
    def _mark_node_inactive(schedule_id: Optional[int], node_id: Optional[str]) -> None:
        """Remove a finished node ID from the active Redis set."""
        if not schedule_id or not node_id:
            return
        try:
            _rc = FlowExecutorService._get_exec_redis_client()
            _rc.srem(f"exec_active_nodes:{schedule_id}", str(node_id))
        except Exception as err:
            logger.debug(f"Active node unmark warning for schedule {schedule_id}: {err}")

    @staticmethod
    def _clear_active_nodes(schedule_id: Optional[int]) -> None:
        """Clear all tracked active node IDs for a schedule."""
        if not schedule_id:
            return
        try:
            _rc = FlowExecutorService._get_exec_redis_client()
            _rc.delete(f"exec_active_nodes:{schedule_id}")
        except Exception as err:
            logger.debug(f"Active node clear warning for schedule {schedule_id}: {err}")

    @staticmethod
    def get_active_nodes(schedule_id: Optional[int]) -> List[str]:
        """Fetch sorted list of currently executing node IDs for a schedule."""
        if not schedule_id:
            return []
        try:
            _rc = FlowExecutorService._get_exec_redis_client()
            members = _rc.smembers(f"exec_active_nodes:{schedule_id}") or set()
            return sorted(str(m) for m in members if m is not None and str(m) != "")
        except Exception:
            return []

    @staticmethod
    def _resolve_mobile_device_targets(db: Session, product_id: int, max_concurrency: int = None, mobile_parallel_mode: str = 'distribute', mobile_device_ids: list = None) -> list:
        """Resolve active mobile device IDs for parallel execution."""
        if not product_id:
            return []
        try:
            from app.models.product_models import ProductMobileDeviceDB
            query = db.query(ProductMobileDeviceDB).filter(
                ProductMobileDeviceDB.product_id == product_id,
                ProductMobileDeviceDB.is_active == True
            ).order_by(ProductMobileDeviceDB.id.asc())
            devices = query.all()
            if mobile_device_ids:
                allowed = {int(d) for d in mobile_device_ids if str(d).isdigit()}
                devices = [d for d in devices if d.id in allowed]
            device_ids = [d.id for d in devices]
            if not device_ids and not mobile_device_ids:
                from app.services.mobile_device_pool_service import MobileDevicePoolService
                adb_devs = MobileDevicePoolService.get_connected_adb_devices()
                device_ids = [d["serial"] for d in adb_devs if d.get("state") == "device" and d.get("serial")]
            if mobile_parallel_mode == 'distribute' and max_concurrency and max_concurrency > 0:
                return device_ids[:max_concurrency]
            return device_ids
        except Exception as err:
            logger.warning(f"Could not resolve mobile device targets: {err}")
            return []

    @staticmethod
    def execute_flow_logic(db: Session, flow_meta: dict, product_id: int, env_id: int, company_id: int, variables_dict: dict, feature_name: str = "Unknown Feature", schedule_id: int = None, user_id: int = 1, capture_video: bool = False, capture_screenshot: bool = False, flow_type: str = 'api', visible_execution: bool = False, dataset_row: dict = None, failed_item_ids: list = None, device_id: int = None, mobile_parallel_mode: str = 'distribute', mobile_device_ids: list = None, max_concurrency: int = None, _only_path_numbers: set = None, _base_batch_id: str = None):
        # (imports now at top of file)

        # Resolve fallback env if none provided
        if not env_id and product_id:
            from app.services.environment_service import EnvironmentService
            envs = EnvironmentService.get_by_project(db, product_id)
            if envs:
                fallback_env = envs[0]
                env_id = fallback_env.id
                logger.info(f"      ℹ️ Resolved null env_id in execute_flow_logic to fallback environment ID: {env_id}")
        
        global_timeout_ms = None
        global_retry_actions = None
        global_retry_test = 0
        eff_ft = flow_meta.get('flow_type') or flow_type or 'api'
        schedule = None
        if schedule_id:
            from app.models.schedule_models import ScheduleModel
            schedule = db.query(ScheduleModel).filter(ScheduleModel.id == schedule_id).first()
            if schedule:
                if schedule.duration_seconds:
                    global_timeout_ms = schedule.duration_seconds
                if schedule.virtual_users is not None:
                    global_retry_actions = schedule.virtual_users
                if schedule.ramp_up_seconds is not None:
                    global_retry_test = schedule.ramp_up_seconds
                if not flow_meta.get('flow_type'):
                    eff_ft = getattr(schedule, 'flow_type', None) or eff_ft

        dast_proxy_url = None
        if schedule_id and eff_ft != 'mobile':
            try:
                from app.services.dast_service import DastService
                dast_opts = DastService.get_dast_options(schedule_id, db=db)
                if dast_opts.get("enabled") and DastService.check_health().get("available"):
                    dast_proxy_url = getattr(settings, "ZAP_PROXY_URL", "http://zap:8080")
                    logger.info(f"🛡️ [DAST] Proxying execution traffic via OWASP ZAP ({dast_proxy_url}) for schedule {schedule_id}")
            except Exception as dast_init_err:
                logger.warning(f"🛡️ [DAST] Could not initialize ZAP proxy check: {dast_init_err}")

        from app.models.api_test_history_models import ApiExecutionHistory, WebExecutionHistory, MobileExecutionHistory
        if eff_ft == 'mobile':
            HistoryModel = MobileExecutionHistory
        elif eff_ft in ['e2e', 'web']:
            HistoryModel = WebExecutionHistory
        else:
            HistoryModel = ApiExecutionHistory

        current_session_retry_count = 0
        existing_batch_id = None
        if failed_item_ids:
            clean_ids = [int(x) for x in failed_item_ids if str(x).isdigit()]
            if schedule_id:
                from sqlalchemy import func
                max_retry = db.query(func.max(HistoryModel.retry_count)).filter(HistoryModel.schedule_id == schedule_id).scalar()
                hist_count = db.query(func.count(HistoryModel.id)).filter(HistoryModel.schedule_id == schedule_id).scalar()
                if hist_count and hist_count > 0:
                    current_session_retry_count = (max_retry or 0) + 1
                first_hist = db.query(HistoryModel.batch_id).filter(HistoryModel.schedule_id == schedule_id).order_by(HistoryModel.id.desc()).first()
                if first_hist and first_hist[0]:
                    existing_batch_id = first_hist[0]
            if (current_session_retry_count == 0 or not existing_batch_id) and clean_ids:
                from sqlalchemy import func
                for HM in (MobileExecutionHistory, WebExecutionHistory, ApiExecutionHistory):
                    if current_session_retry_count == 0:
                        max_r = db.query(func.max(HM.retry_count)).filter(HM.id.in_(clean_ids)).scalar()
                        if max_r is not None:
                            current_session_retry_count = (max_r or 0) + 1
                    if not existing_batch_id:
                        first_hist = db.query(HM.batch_id).filter(HM.id.in_(clean_ids)).first()
                        if first_hist and first_hist[0]:
                            existing_batch_id = first_hist[0]
                    if current_session_retry_count > 0 and existing_batch_id:
                        break

        if _base_batch_id:
            base_batch_id = _base_batch_id
        elif existing_batch_id:
            base_prefix = re.sub(r'(_path|_retry).*$', '', existing_batch_id)
            base_batch_id = base_prefix
        else:
            base_batch_id = f"sched_{uuid.uuid4().hex}"

        history_buffer = []
        flow_success_count = 0
        flow_fail_count = 0
        e2e_executor = None

        try:
            # 1. Load full flow data with cards (Robust field access)
            p_id = flow_meta.get('project_id') or flow_meta.get('projectId')
            f_id = flow_meta.get('id')

            persist_project_id = product_id
            if env_id and db is not None:
                try:
                    from app.models.environment_model import Environment as _EnvModel
                    _env_obj = db.query(_EnvModel).filter(_EnvModel.id == env_id).first()
                    if _env_obj and _env_obj.project_id:
                        persist_project_id = _env_obj.project_id
                except Exception:
                    pass
            if not persist_project_id and p_id and db is not None:
                try:
                    _feat = db.query(FeatureModel).filter(FeatureModel.id == p_id).first()
                    if _feat and _feat.product_id:
                        persist_project_id = _feat.product_id
                except Exception:
                    pass
            
            # If flow_meta already contains the nodes/edges, we can skip redundant loading
            # unless definitive_only is required and flow_meta was not explicitly loaded as definitive.
            definitive_only = FlowService.is_definitive_only_schedule(db, schedule_id)
            if 'nodes' in flow_meta and flow_meta['nodes'] and (not definitive_only or flow_meta.get('is_definitive')):
                flow_data = flow_meta
            else:
                flow_data = FlowService.load(db, p_id, company_id, f_id, definitive_only=definitive_only)
            
            cards = flow_data.get('cardData', {})
            nodes = flow_data.get('nodes', [])
            edges = flow_data.get('edges', [])

            # Resolve effective flow type robustly: prefer actual flow's type when e2e/mobile
            loaded_ft = flow_data.get('flow_type') or flow_meta.get('flow_type')
            if loaded_ft in ['mobile', 'e2e', 'web']:
                effective_flow_type = loaded_ft
            elif flow_type in ['mobile', 'e2e', 'web']:
                effective_flow_type = flow_type
            else:
                # Check if cards only contain e2eSteps and 0 apiCalls
                has_any_e2e = any(bool((c or {}).get('e2eSteps')) for c in (cards or {}).values())
                has_any_api = any(bool((c or {}).get('apiCalls')) for c in (cards or {}).values())
                if has_any_e2e and not has_any_api:
                    effective_flow_type = 'e2e'
                else:
                    effective_flow_type = loaded_ft or flow_type or 'api'
            
            logger.info(f"📊 [execute_flow_logic] Loaded Flow ID: {f_id} ({effective_flow_type}) - {len(nodes)} nodes, {len(edges)} edges")
            if not nodes:
                logger.warning(f"⚠️ No nodes found in flow data (Flow ID: {f_id})!")
            
            # Build Graph (Adjacency List)
            adj = {n['id']: [] for n in nodes}
            in_degree = {n['id']: 0 for n in nodes}
            
            # Filter valid edges (where both source and target exist)
            node_ids = set(n['id'] for n in nodes)
            valid_edges = [e for e in edges if e['source'] in node_ids and e['target'] in node_ids]
            
            logger.info(f"🔗 Validated {len(valid_edges)}/{len(edges)} edges.")

            node_map = {n['id']: n for n in nodes}
            condition_nodes = set()
            loop_nodes = set()
            try_catch_nodes = set()
            for nid in node_ids:
                c_obj = cards.get(nid) if cards else None
                n_data = (node_map.get(nid) or {}).get('data') or {}
                c_ntype = c_obj.get('nodeType') if isinstance(c_obj, dict) else None
                d_ntype = n_data.get('nodeType') if isinstance(n_data, dict) else None
                if c_ntype in ('condition', 'loop', 'try_catch'):
                    ntype = c_ntype
                elif d_ntype in ('condition', 'loop', 'try_catch'):
                    ntype = d_ntype
                elif isinstance(c_obj, dict) and c_obj.get('conditionConfig'):
                    ntype = 'condition'
                elif isinstance(n_data, dict) and n_data.get('conditionConfig'):
                    ntype = 'condition'
                else:
                    ntype = c_ntype or d_ntype
                if ntype == 'condition':
                    condition_nodes.add(nid)
                elif ntype == 'loop':
                    loop_nodes.add(nid)
                elif ntype == 'try_catch':
                    try_catch_nodes.add(nid)

            control_flow_nodes = condition_nodes | loop_nodes | try_catch_nodes
            condition_branches = {nid: {'true': [], 'false': []} for nid in condition_nodes}
            loop_branches = {nid: {'loop': [], 'done': []} for nid in loop_nodes}
            try_catch_branches = {nid: {'try': [], 'catch': []} for nid in try_catch_nodes}

            for edge in valid_edges:
                src, tgt = edge['source'], edge['target']
                if tgt not in adj[src]:
                    adj[src].append(tgt)
                in_degree[tgt] += 1
                s_handle = str(edge.get('sourceHandle') or edge.get('source_handle') or '').strip().lower()
                e_label = str(edge.get('label') or '').strip().upper()
                if src in condition_branches:
                    if (
                        s_handle in ('true', 't', 'yes', 'sim')
                        or e_label in ('T', 'TRUE', 'SIM', 'VERDADEIRO', 'YES')
                        or e_label.startswith(('TRUE', 'SIM', 'VERDADEIRO'))
                    ):
                        if tgt not in condition_branches[src]['true']:
                            condition_branches[src]['true'].append(tgt)
                    elif (
                        s_handle in ('false', 'f', 'no', 'nao', 'não', 'else')
                        or e_label in ('F', 'FALSE', 'NAO', 'NÃO', 'FALSO', 'NO', 'ELSE', 'SENAO', 'SENÃO')
                        or e_label.startswith(('FALSE', 'NAO', 'NÃO', 'FALSO', 'ELSE', 'SENAO', 'SENÃO'))
                    ):
                        if tgt not in condition_branches[src]['false']:
                            condition_branches[src]['false'].append(tgt)
                    elif not condition_branches[src]['true']:
                        if tgt not in condition_branches[src]['true']:
                            condition_branches[src]['true'].append(tgt)
                    else:
                        if tgt not in condition_branches[src]['false']:
                            condition_branches[src]['false'].append(tgt)
                elif src in loop_branches:
                    if s_handle in ('loop', 'l') or e_label.startswith('LOOP') or e_label == 'L':
                        if tgt not in loop_branches[src]['loop']:
                            loop_branches[src]['loop'].append(tgt)
                    elif s_handle in ('done', 'd') or e_label.startswith('DONE') or e_label == 'D':
                        if tgt not in loop_branches[src]['done']:
                            loop_branches[src]['done'].append(tgt)
                    elif not loop_branches[src]['loop']:
                        if tgt not in loop_branches[src]['loop']:
                            loop_branches[src]['loop'].append(tgt)
                    else:
                        if tgt not in loop_branches[src]['done']:
                            loop_branches[src]['done'].append(tgt)
                elif src in try_catch_branches:
                    if s_handle in ('try', 't') or e_label.startswith('TRY') or e_label == 'T':
                        if tgt not in try_catch_branches[src]['try']:
                            try_catch_branches[src]['try'].append(tgt)
                    elif s_handle in ('catch', 'err', 'e') or e_label.startswith(('CATCH', 'ERR')) or e_label == 'E':
                        if tgt not in try_catch_branches[src]['catch']:
                            try_catch_branches[src]['catch'].append(tgt)
                    elif not try_catch_branches[src]['try']:
                        if tgt not in try_catch_branches[src]['try']:
                            try_catch_branches[src]['try'].append(tgt)
                    else:
                        if tgt not in try_catch_branches[src]['catch']:
                            try_catch_branches[src]['catch'].append(tgt)
                logger.debug(f"   Edge: {src} -> {tgt}")

            # FIND ALL PATHS (Scenarios) to run from START to END independently
            roots = [n['id'] for n in nodes if in_degree[n['id']] == 0]
            
            def get_x_pos(nid):
                n = next((x for x in nodes if x['id'] == nid), None)
                return n['position']['x'] if n else 0
            roots.sort(key=get_x_pos)

            all_paths = []
            def dfs_paths(current_id, current_path):
                if current_id in control_flow_nodes:
                    all_paths.append(current_path)
                    return
                neighbors = adj.get(current_id, [])
                if not neighbors:
                    all_paths.append(current_path)
                else:
                    for nxt in neighbors:
                        if nxt not in current_path: # Detect cycle
                            dfs_paths(nxt, current_path + [nxt])
                        else:
                            all_paths.append(current_path)

            for r in roots:
                dfs_paths(r, [r])
                
            logger.info(f"🛣️ Found {len(all_paths)} possible execution paths (scenarios).")

            flow_failed = False
            flow_success_count = 0
            flow_fail_count = 0 

            base_variables_dict = copy.deepcopy(variables_dict)
            if dataset_row and isinstance(dataset_row, dict):
                logger.info("Injecting dataset_row variables into execution context")
                for dk, dv in dataset_row.items():
                    norm_dk = str(dk).strip().upper()
                    if norm_dk:
                        base_variables_dict[norm_dk] = dv

            final_variables = copy.deepcopy(base_variables_dict)

            # Deduplicate paths (prevent redundant execution if graph has multiple identical paths)
            all_paths = list(dict.fromkeys(tuple(p) for p in all_paths))
            all_paths = [list(p) for p in all_paths]
            path_entries = [(idx + 1, path) for idx, path in enumerate(all_paths)]
            
            # Retry Filtering: Filter scenario paths containing failed nodes/batches if this is a retry execution
            failed_node_ids = set()
            failed_path_numbers = set()
            if failed_item_ids:
                clean_failed_item_ids = []
                for item in failed_item_ids:
                    item_str = str(item).strip()
                    try:
                        clean_failed_item_ids.append(int(item))
                    except (ValueError, TypeError):
                        if item_str:
                            failed_node_ids.add(item_str)

                if clean_failed_item_ids:
                    failed_recs = db.query(HistoryModel).filter(HistoryModel.id.in_(clean_failed_item_ids)).all()
                    if not failed_recs:
                        for HM in (MobileExecutionHistory, WebExecutionHistory, ApiExecutionHistory):
                            if HM != HistoryModel:
                                failed_recs = db.query(HM).filter(HM.id.in_(clean_failed_item_ids)).all()
                                if failed_recs:
                                    break
                    
                    target_recs = []
                    f_id = flow_data.get('id') or flow_data.get('flow_id') or flow_meta.get('id') or flow_meta.get('flow_id')
                    p_id = flow_data.get('project_id') or flow_meta.get('project_id') or flow_meta.get('projectId')
                    for fr in failed_recs:
                        if fr.flow_id and f_id and str(fr.flow_id) == str(f_id):
                            target_recs.append(fr)
                        elif fr.project_id and p_id and str(fr.project_id) == str(p_id):
                            target_recs.append(fr)
                        elif not fr.flow_id and not fr.project_id:
                            target_recs.append(fr)

                    # If failed_recs exist in DB but none belong to this flow, skip this flow during retry
                    if failed_recs and not target_recs:
                        logger.info(f"⏭️ Skipping Flow {f_id} (Project {p_id}) during retry: none of the failed items belong to this flow.")
                        return 0, 0

                    for fr in target_recs:
                        if fr.node_id:
                            failed_node_ids.add(str(fr.node_id))
                        if fr.node_name:
                            failed_node_ids.add(str(fr.node_name))
                        if fr.batch_id:
                            match = re.search(r'_path_(\d+)', str(fr.batch_id))
                            if match:
                                failed_path_numbers.add(int(match.group(1)))
                        if fr.api_id and cards:
                            for n_id, card_data in cards.items():
                                e2e_steps = card_data.get('e2eSteps', []) or []
                                api_calls = card_data.get('apiCalls', []) or []
                                all_step_ids = [str(s.get('id')) for s in (e2e_steps + api_calls) if isinstance(s, dict) and s.get('id')]
                                if str(fr.api_id) in all_step_ids:
                                    failed_node_ids.add(str(n_id))

            selected_path_entries = path_entries
            if failed_path_numbers:
                # Ground-truth path filtering: isolate only the scenario paths where failures actually occurred
                filtered_entries = [pe for pe in path_entries if pe[0] in failed_path_numbers]
                if filtered_entries:
                    selected_path_entries = filtered_entries
                    logger.info(f"🎯 [RETRY FILTER] Isolating scenario paths by failed path numbers: {len(selected_path_entries)} of {len(path_entries)} path(s) selected (paths: {[pe[0] for pe in selected_path_entries]}).")
                else:
                    logger.info(f"⚠️ [RETRY FILTER] Path numbers {failed_path_numbers} not found in path entries; executing all paths.")
            elif failed_node_ids:
                # Fallback path filtering by node IDs when path numbers are unavailable (e.g. canvas retry)
                filtered_entries = [
                    pe for pe in path_entries 
                    if any(
                        str(nid) in failed_node_ids 
                        or (cards and cards.get(str(nid), {}).get('name') in failed_node_ids) 
                        for nid in pe[1]
                    )
                ]
                if filtered_entries:
                    selected_path_entries = filtered_entries
                    logger.info(f"🎯 [RETRY FILTER] Isolating scenario paths by failed node IDs: {len(selected_path_entries)} of {len(path_entries)} path(s) selected (paths: {[pe[0] for pe in selected_path_entries]}).")
                else:
                    logger.info(f"⚠️ [RETRY FILTER] No nodes in Flow matched failed node IDs {failed_node_ids}; skipping execution.")
                    return 0, 0

            if _only_path_numbers is not None:
                selected_path_entries = [(pn, pnodes) for pn, pnodes in selected_path_entries if pn in _only_path_numbers]

            logger.info(f"   Found {len(selected_path_entries)} unique path(s) to execute out of {len(path_entries)} total.")

            if (
                _only_path_numbers is None
                and effective_flow_type == 'mobile'
                and mobile_parallel_mode == 'distribute'
                and device_id is None
                and len(selected_path_entries) > 1
            ):
                target_devices = FlowExecutorService._resolve_mobile_device_targets(
                    db, product_id, max_concurrency=max_concurrency,
                    mobile_parallel_mode=mobile_parallel_mode, mobile_device_ids=mobile_device_ids
                )
                requested_workers = max_concurrency if (max_concurrency and max_concurrency > 0) else len(target_devices)
                path_workers = min(len(selected_path_entries), requested_workers or 1, len(target_devices) if target_devices else 1)
                if path_workers > 1:
                    logger.info(f"📱 [MOBILE DISTRIBUTE] Splitting {len(selected_path_entries)} scenario path(s) across {path_workers} parallel device worker(s).")
                    def _run_single_path(pn):
                        thread_db = SessionLocal()
                        try:
                            return FlowExecutorService.execute_flow_logic(
                                thread_db, flow_meta, product_id, env_id, company_id,
                                copy.deepcopy(variables_dict), feature_name=feature_name,
                                schedule_id=schedule_id, user_id=user_id,
                                capture_video=capture_video, capture_screenshot=capture_screenshot,
                                flow_type=flow_type, visible_execution=visible_execution,
                                dataset_row=dataset_row, failed_item_ids=failed_item_ids,
                                device_id=None, mobile_parallel_mode=mobile_parallel_mode,
                                mobile_device_ids=mobile_device_ids, max_concurrency=max_concurrency,
                                _only_path_numbers={pn},
                                _base_batch_id=base_batch_id
                            )
                        finally:
                            thread_db.close()

                    with concurrent.futures.ThreadPoolExecutor(max_workers=path_workers) as path_executor:
                        path_results = list(path_executor.map(_run_single_path, [pn for pn, _ in selected_path_entries]))
                    total_s = sum(r[0] for r in path_results)
                    total_f = sum(r[1] for r in path_results)
                    return total_s, total_f

            async def run_paths():
                nonlocal flow_success_count, flow_fail_count, flow_failed, e2e_executor, final_variables, history_buffer
                path_cache = {}
                pending_paths = [(pn, list(pnodes), {}) for pn, pnodes in selected_path_entries]
                next_path_number = max((pn for pn, _ in path_entries), default=0) + 1
                MAX_DYNAMIC_PATHS = 50
                total_paths_scheduled = len(pending_paths)

                async def _execute_path_entry(path_number, path_nodes, forced_branch_choices):
                    nonlocal flow_success_count, flow_fail_count, flow_failed, e2e_executor, final_variables, history_buffer, next_path_number, total_paths_scheduled
                    logger.info(f"🛣️ === Executing Scenario Path {path_number} === 🛣️")
                    resolved_branch_choices = {}
                    
                    # Each path is a separate logical execution batch, preserving original path_number
                    batch_id = f"{base_batch_id}_path_{path_number}"
                    base_video_dir = "/app/data/videos" if os.path.exists("/app") else os.path.abspath("data/videos")
                    video_dir = os.path.join(base_video_dir, batch_id)
                    os.makedirs(video_dir, exist_ok=True)
                    
                    # Reset states fully for each scenario path
                    current_path_vars = copy.deepcopy(base_variables_dict)
                    flow_session = requests.Session()
                    flow_session.trust_env = False
                    if dast_proxy_url:
                        flow_session.proxies = {"http": dast_proxy_url, "https": dast_proxy_url}
                        flow_session.verify = False
                    try:
                        from requests.adapters import HTTPAdapter
                        http_adapter = HTTPAdapter(pool_connections=50, pool_maxsize=50)
                        flow_session.mount('http://', http_adapter)
                        flow_session.mount('https://', http_adapter)
                    except Exception as pool_err:
                        logger.warning(f"Could not configure HTTPAdapter pool on flow_session: {pool_err}")
                    
                    # For mobile execution, keep Appium driver session alive across scenario paths
                    # and cleanly restart the app to initial state. For web/API, reset executor.
                    if effective_flow_type == 'mobile':
                        if e2e_executor:
                            logger.info(f"📱 [Mobile] Reusing Appium session for Scenario Path {path_number}. Restarting app...")
                            await e2e_executor.restart()
                            if capture_video:
                                await e2e_executor.start_screen_recording(video_dir)
                    else:
                        e2e_executor = None

                    path_success = True

                    longest_prefix_len = 0
                    cached_state = None
                    # Never skip prefix nodes during retry runs or in mobile/e2e/web executions.
                    # Each scenario path must execute completely from the beginning (node 0) to the end.
                    is_retry_run = bool(failed_item_ids) or current_session_retry_count > 0
                    if not is_retry_run and effective_flow_type not in ['mobile', 'e2e', 'web']:
                        for i in range(len(path_nodes), 0, -1):
                            prefix = tuple(path_nodes[:i])
                            if prefix in path_cache:
                                longest_prefix_len = i
                                cached_state = path_cache[prefix]
                                break
                    
                    if cached_state:
                        logger.info(f"⏭️ [CACHE HIT] Puling {longest_prefix_len} nodes! Injecting saved state from prefix {prefix}")
                        current_path_vars = copy.deepcopy(cached_state["vars"])
                        is_e2e_flow = effective_flow_type in ['e2e', 'mobile', 'web']
                        if is_e2e_flow:
                            if effective_flow_type == 'mobile':
                                from app.services.appium_executor_service import AppiumExecutorService
                                e2e_executor = AppiumExecutorService()
                                await e2e_executor.start(
                                    video_dir=video_dir if capture_video else None,
                                    db=db,
                                    product_id=product_id,
                                    device_id=device_id,
                                    allowed_device_ids=mobile_device_ids
                                )
                            else:
                                from app.services.playwright_executor_service import PlaywrightExecutorService
                                e2e_executor = PlaywrightExecutorService(headless=not visible_execution, proxy_url=dast_proxy_url)
                                e2e_executor.schedule_id = schedule_id
                                e2e_executor.project_id = product_id
                                await e2e_executor.start(video_dir=video_dir if capture_video else None, storage_state=cached_state.get("storage_state"))
                                if cached_state.get("url"):
                                    try:
                                        await e2e_executor._page.goto(cached_state["url"])
                                        await e2e_executor._wait_for_loading_to_finish()
                                    except Exception as e:
                                        logger.warning(f"Failed to navigate to cached URL: {e}")

                    def _collect_branch_nodes(start_ids, visited_seed):
                        branch_queue = list(start_ids)
                        visited_branch = set(visited_seed)
                        branch_ordered = []
                        while branch_queue:
                            nxt_id = branch_queue.pop(0)
                            if nxt_id in visited_branch:
                                continue
                            visited_branch.add(nxt_id)
                            branch_ordered.append(nxt_id)
                            if nxt_id not in control_flow_nodes:
                                for child_id in adj.get(nxt_id, []):
                                    if child_id not in visited_branch:
                                        branch_queue.append(child_id)
                        return branch_ordered

                    def _expand_branch_paths(start_ids, blocked_ids):
                        routes = []
                        blocked = set(blocked_ids or ())

                        def _dfs_branch(nid, cur):
                            if nid in blocked or nid in cur:
                                if cur:
                                    routes.append(list(cur))
                                return
                            next_cur = cur + [nid]
                            if nid in control_flow_nodes:
                                routes.append(next_cur)
                                return
                            neighbors = [ch for ch in adj.get(nid, []) if ch not in blocked]
                            if not neighbors:
                                routes.append(next_cur)
                            else:
                                for ch in neighbors:
                                    if ch not in next_cur:
                                        _dfs_branch(ch, next_cur)
                                    else:
                                        routes.append(next_cur)

                        for sid in (start_ids or []):
                            _dfs_branch(sid, [])

                        deduped = []
                        seen_routes = set()
                        for r in routes:
                            key = tuple(r)
                            if r and key not in seen_routes:
                                seen_routes.add(key)
                                deduped.append(r)
                        return deduped

                    def _set_path_var(k_name, v_val):
                        if not k_name:
                            return
                        current_path_vars[str(k_name)] = v_val
                        current_path_vars[str(k_name).upper()] = v_val

                    def _get_path_var(k_name, default=None):
                        if k_name in current_path_vars:
                            return FlowExecutorService._unwrap_var_entry(current_path_vars[k_name])
                        up = str(k_name).strip().upper()
                        if up in current_path_vars:
                            return FlowExecutorService._unwrap_var_entry(current_path_vars[up])
                        for existing_k, existing_v in current_path_vars.items():
                            if str(existing_k).strip().upper() == up:
                                return FlowExecutorService._unwrap_var_entry(existing_v)
                        return default

                    async def _eval_runtime_condition(cond_cfg):
                        nonlocal e2e_executor
                        cond_cfg = cond_cfg if isinstance(cond_cfg, dict) else {}
                        cond_type = str(cond_cfg.get('conditionType') or 'text_present').lower()
                        raw_target = str(cond_cfg.get('target') or '')
                        raw_expected = str(cond_cfg.get('expectedValue') or '')
                        resolved_target = raw_target
                        resolved_expected = raw_expected
                        detail = {
                            'condition_type': cond_type,
                            'target': raw_target,
                            'resolved_target': resolved_target,
                            'expected_value': resolved_expected,
                            'actual_value': '',
                            'current_url': '',
                            'reason': '',
                        }
                        try:
                            resolved_target = FlowExecutorService.replace_vars(raw_target, current_path_vars)
                            resolved_expected = FlowExecutorService.replace_vars(raw_expected, current_path_vars)
                            detail['resolved_target'] = resolved_target
                            detail['expected_value'] = resolved_expected
                            resolved_cfg = {**cond_cfg, 'target': resolved_target, 'expectedValue': resolved_expected}
                            is_e2e_flow = effective_flow_type in ['e2e', 'mobile', 'web']
                            if cond_type in ('var_equals', 'var_not_equals', 'var_contains', 'var_is_empty', 'var_is_not_empty'):
                                trimmed_raw = raw_target.strip()
                                is_template_var = trimmed_raw.startswith('{{') and trimmed_raw.endswith('}}')
                                var_key = trimmed_raw[2:-2].strip() if is_template_var else trimmed_raw
                                found_val = _get_path_var(var_key, None) if var_key else None
                                if found_val is not None:
                                    actual_val = str(found_val)
                                elif is_template_var or (
                                    re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.\-]*', trimmed_raw or '')
                                    and resolved_target == raw_target
                                ):
                                    actual_val = ""
                                else:
                                    actual_val = str(resolved_target)
                                detail['actual_value'] = actual_val
                                if cond_type == 'var_equals':
                                    res_bool = (actual_val == resolved_expected) or (actual_val.strip() == resolved_expected.strip())
                                    detail['reason'] = f"'{actual_val}' {'==' if res_bool else '!='} '{resolved_expected}'"
                                    return res_bool, resolved_target, detail
                                if cond_type == 'var_not_equals':
                                    res_bool = not ((actual_val == resolved_expected) or (actual_val.strip() == resolved_expected.strip()))
                                    detail['reason'] = f"'{actual_val}' {'!=' if res_bool else '=='} '{resolved_expected}'"
                                    return res_bool, resolved_target, detail
                                if cond_type == 'var_contains':
                                    res_bool = resolved_expected.lower() in actual_val.lower()
                                    detail['reason'] = f"'{actual_val}' {'contém' if res_bool else 'não contém'} '{resolved_expected}'"
                                    return res_bool, resolved_target, detail
                                if cond_type == 'var_is_empty':
                                    res_bool = not actual_val.strip()
                                    detail['reason'] = "Variável vazia" if res_bool else f"Variável não vazia ('{actual_val}')"
                                    return res_bool, resolved_target, detail
                                res_bool = bool(actual_val.strip())
                                detail['reason'] = f"Variável preenchida ('{actual_val}')" if res_bool else "Variável vazia"
                                return res_bool, resolved_target, detail

                            if is_e2e_flow and e2e_executor is None:
                                if effective_flow_type == 'mobile':
                                    from app.services.appium_executor_service import AppiumExecutorService
                                    e2e_executor = AppiumExecutorService()
                                    await e2e_executor.start(
                                        video_dir=video_dir if capture_video else None,
                                        db=db,
                                        product_id=product_id,
                                        device_id=device_id,
                                        allowed_device_ids=mobile_device_ids
                                    )
                                else:
                                    from app.services.playwright_executor_service import PlaywrightExecutorService
                                    e2e_executor = PlaywrightExecutorService(headless=not visible_execution, proxy_url=dast_proxy_url)
                                    e2e_executor.schedule_id = schedule_id
                                    e2e_executor.project_id = product_id
                                    await e2e_executor.start(video_dir=video_dir if capture_video else None)

                            cond_res = await e2e_executor.evaluate_condition(resolved_cfg) if (e2e_executor and hasattr(e2e_executor, 'evaluate_condition')) else False
                            exec_detail = getattr(e2e_executor, '_last_condition_detail', None) if e2e_executor else None
                            if isinstance(exec_detail, dict):
                                detail.update({k: v for k, v in exec_detail.items() if v is not None})
                            if not detail.get('reason'):
                                detail['reason'] = f"Condição '{cond_type}' retornou {'TRUE' if cond_res else 'FALSE'}"
                            return bool(cond_res), resolved_target, detail
                        except Exception as eval_exc:
                            logger.warning(f"🔀 [IF/ELSE] Error evaluating runtime condition ({cond_cfg}): {eval_exc}")
                            detail['reason'] = f"Erro ao avaliar condição: {eval_exc}"
                            return False, resolved_target, detail

                    def _save_control_history(node_id_ref, node_name_lbl, api_name_lbl, status_txt, resp_txt, dur_ms, status_code_val=200, err_msg=None):
                        nonlocal flow_success_count
                        try:
                            actual_exec_type = "mobile" if effective_flow_type == 'mobile' else ("web" if effective_flow_type in ['e2e', 'web'] else "api")
                            if effective_flow_type == 'mobile' and e2e_executor:
                                _acq = getattr(e2e_executor, '_acquired_device_info', None) or {}
                                _dev_obj = _acq.get('device')
                                _dev_lbl = (getattr(_dev_obj, 'label', None) or _acq.get('device_name') or (getattr(e2e_executor, '_settings', {}) or {}).get('device_name') or '').strip()
                                if _dev_lbl:
                                    resp_txt = f"{resp_txt} [Device: {_dev_lbl}]"
                            hist_entry = ExecutionHistoryCreate(
                                batch_id=f"{base_batch_id}_path_{path_number}",
                                api_id=str(node_id_ref),
                                api_name=str(api_name_lbl)[:255] if api_name_lbl is not None else None,
                                project_id=p_id or product_id,
                                flow_id=flow_meta.get('id'),
                                node_id=str(node_id_ref),
                                schedule_id=schedule_id,
                                feature_name=str(feature_name)[:255] if feature_name is not None else None,
                                node_name=str(node_name_lbl)[:255] if node_name_lbl is not None else None,
                                method=actual_exec_type.upper(),
                                url="",
                                status_code=status_code_val,
                                status_text=status_txt,
                                response_body=resp_txt,
                                error_message=err_msg,
                                response_time=dur_ms,
                                environment_id=env_id,
                                execution_type=actual_exec_type,
                                retry_count=current_session_retry_count
                            )
                            HistoryService.save_batch(db, [hist_entry], user_id)
                            if status_code_val < 400:
                                flow_success_count += 1
                        except Exception as save_ctrl_err:
                            logger.warning(f"⚠️ Could not save control node history for '{node_id_ref}': {save_ctrl_err}")
                            try:
                                db.rollback()
                            except Exception:
                                pass

                    def _enter_catch_for_try(tc_id_val, fail_count_start_val):
                        nonlocal path_success
                        tc_card = cards.get(tc_id_val) or {}
                        tc_meta = (node_map.get(tc_id_val) or {}).get('data') or {}
                        tc_cfg = (
                            tc_meta.get('tryCatchConfig')
                            or tc_card.get('tryCatchConfig')
                            or (tc_card.get('envData') or {}).get('__tryCatchConfig')
                            or {}
                        )
                        continue_on_error = bool(tc_cfg.get('continueOnError', True))
                        err_var = str(tc_cfg.get('errorVar') or 'last_error').strip() or 'last_error'
                        _set_path_var(err_var, f"Error in node {last_executed_node_id}")
                        _set_path_var('failed_node', str(last_executed_node_id or ''))
                        _save_control_history(
                            tc_id_val,
                            tc_card.get('name') or 'Tratamento de Erro (TRY / CATCH)',
                            f"TRY/CATCH: Error caught ({last_executed_node_id}) -> CATCH",
                            "Catch Triggered",
                            f"Caught error from node '{last_executed_node_id}' -> Running CATCH branch",
                            0,
                        )
                        path_success = True
                        catch_nodes = _collect_branch_nodes(try_catch_branches[tc_id_val].get('catch', []), set())
                        caught_fail_delta = max(0, flow_fail_count - fail_count_start_val)
                        dynamic_nodes[node_idx:node_idx] = catch_nodes + [("__CATCH_FINALIZE__", tc_id_val, continue_on_error, caught_fail_delta)]

                    dynamic_nodes = list(path_nodes)
                    node_idx = longest_prefix_len
                    loop_runtime_state = {}
                    last_executed_node_id = None
                    prev_active_node_id = None
                    while node_idx < len(dynamic_nodes):
                        current_id = dynamic_nodes[node_idx]
                        node_idx += 1
                        if FlowExecutorService._is_execution_cancelled(schedule_id):
                            logger.info(f"🛑 Execution {schedule_id} cancelled by user. Stopping at node {current_id}.")
                            path_success = False
                            break

                        # Handle Tuple Sentinels BEFORE normal fail-fast check
                        if isinstance(current_id, tuple):
                            sentinel_type = current_id[0]
                            if sentinel_type == "__TRY_CATCH_END__":
                                _, tc_id_val, fail_count_start_val = current_id
                                if path_success:
                                    continue
                                _enter_catch_for_try(tc_id_val, fail_count_start_val)
                                continue
                            if sentinel_type == "__CATCH_FINALIZE__":
                                _, tc_id_val, continue_on_error, caught_fail_delta = current_id
                                if path_success:
                                    if continue_on_error:
                                        flow_fail_count = max(0, flow_fail_count - caught_fail_delta)
                                        flow_failed = (flow_fail_count > 0)
                                    else:
                                        path_success = False
                                continue
                            if sentinel_type == "__LOOP_STEP__":
                                if path_success:
                                    current_id = current_id[1]
                                else:
                                    pass

                        if not path_success:
                            tc_match_idx = None
                            for rel_i, item in enumerate(dynamic_nodes[node_idx:]):
                                if isinstance(item, tuple) and item[0] == "__TRY_CATCH_END__":
                                    tc_match_idx = node_idx + rel_i
                                    break
                            if tc_match_idx is not None:
                                _, tc_id_val, fail_count_start_val = dynamic_nodes[tc_match_idx]
                                node_idx = tc_match_idx + 1
                                _enter_catch_for_try(tc_id_val, fail_count_start_val)
                                continue
                            logger.warning(f"  🛑 Skipping node {current_id} because path previously failed.")
                            break

                        # Runtime IF / ELSE Conditional Branching
                        if current_id in condition_branches:
                            if schedule_id:
                                FlowExecutorService._mark_node_active(
                                    schedule_id,
                                    str(current_id),
                                    replace_node_id=prev_active_node_id,
                                )
                                prev_active_node_id = str(current_id)
                            cond_card = cards.get(current_id) or {}
                            cond_meta = (node_map.get(current_id) or {}).get('data') or {}
                            cond_cfg = FlowExecutorService._resolve_condition_config(cond_meta, cond_card)
                            cond_start_t = time.time()
                            cond_result, resolved_target, cond_detail = await _eval_runtime_condition(cond_cfg)

                            is_interactive_run = bool(schedule_id) and (schedule is None or not getattr(schedule, 'cron_expression', None))
                            should_pause_at_if = is_interactive_run and (
                                bool(cond_cfg.get('pauseForValidation'))
                                or FlowExecutorService.is_pause_on_if_enabled(schedule_id)
                            )

                            if should_pause_at_if:
                                def _build_safe_vars_snapshot():
                                    snap = {}
                                    for vk, vv in list(current_path_vars.items())[:50]:
                                        key_str = str(vk or '').strip()
                                        if not key_str or key_str.startswith('__'):
                                            continue
                                        if isinstance(vv, dict) and vv.get('type') == 'secret':
                                            snap[key_str] = '••••••••'
                                        else:
                                            unwrapped = FlowExecutorService._unwrap_var_entry(vv)
                                            snap[key_str] = str(unwrapped if unwrapped is not None else '')[:200]
                                    return snap

                                async def _publish_pause_payload(active_cfg, eval_bool, res_target, eval_detail):
                                    shot_b64 = None
                                    if e2e_executor and hasattr(e2e_executor, 'capture_screenshot_b64'):
                                        try:
                                            shot_b64 = await e2e_executor.capture_screenshot_b64()
                                        except Exception:
                                            shot_b64 = None
                                    pause_payload = {
                                        'paused': True,
                                        'node_id': str(current_id),
                                        'node_name': cond_card.get('name') or 'Condicional (IF / ELSE)',
                                        'condition_type': str(active_cfg.get('conditionType') or eval_detail.get('condition_type') or 'text_present'),
                                        'target': str(active_cfg.get('target') or ''),
                                        'resolved_target': str(res_target or ''),
                                        'expected_value': str(active_cfg.get('expectedValue') or ''),
                                        'timeout_ms': active_cfg.get('timeoutMs', 3000),
                                        'actual_value': str(eval_detail.get('actual_value') or ''),
                                        'current_url': str(eval_detail.get('current_url') or ''),
                                        'reason': str(eval_detail.get('reason') or ''),
                                        'evaluated_result': bool(eval_bool),
                                        'branch': 'TRUE' if eval_bool else 'FALSE',
                                        'screenshot_b64': shot_b64,
                                        'variables': _build_safe_vars_snapshot(),
                                        'updated_at': time.time(),
                                    }
                                    FlowExecutorService.set_if_pause_state(schedule_id, pause_payload)

                                try:
                                    await _publish_pause_payload(cond_cfg, cond_result, resolved_target, cond_detail)
                                    logger.info(f"⏸️ [IF/ELSE] Execution {schedule_id} paused at IF '{cond_card.get('name', current_id)}' for validation.")
                                    pause_deadline = time.time() + 600.0
                                    while time.time() < pause_deadline:
                                        if FlowExecutorService._is_execution_cancelled(schedule_id):
                                            path_success = False
                                            break
                                        cmd = FlowExecutorService.pop_if_command(schedule_id)
                                        if cmd:
                                            cmd_action = str(cmd.get('action') or '').lower()
                                            if cmd_action == 'recheck':
                                                test_cfg = dict(cond_cfg)
                                                if cmd.get('condition_type') is not None:
                                                    test_cfg['conditionType'] = cmd['condition_type']
                                                if cmd.get('target') is not None:
                                                    test_cfg['target'] = cmd['target']
                                                if cmd.get('expected_value') is not None:
                                                    test_cfg['expectedValue'] = cmd['expected_value']
                                                if cmd.get('timeout_ms') is not None:
                                                    test_cfg['timeoutMs'] = cmd['timeout_ms']
                                                cond_cfg = test_cfg
                                                cond_result, resolved_target, cond_detail = await _eval_runtime_condition(cond_cfg)
                                                await _publish_pause_payload(cond_cfg, cond_result, resolved_target, cond_detail)
                                            elif cmd_action == 'continue':
                                                break
                                            elif cmd_action == 'force_true':
                                                cond_result = True
                                                cond_detail = {**cond_detail, 'reason': f"Forçado manualmente para TRUE ({cond_detail.get('reason') or ''})"}
                                                break
                                            elif cmd_action == 'force_false':
                                                cond_result = False
                                                cond_detail = {**cond_detail, 'reason': f"Forçado manualmente para FALSE ({cond_detail.get('reason') or ''})"}
                                                break
                                        await asyncio.sleep(0.25)
                                finally:
                                    FlowExecutorService.clear_if_pause_state(schedule_id)

                            cond_dur = int((time.time() - cond_start_t) * 1000)
                            branch_key = 'true' if cond_result else 'false'
                            diag_reason = cond_detail.get('reason') or ''
                            diag_actual = cond_detail.get('actual_value') or ''
                            diag_suffix = f" ({diag_reason})" if diag_reason else (f" (atual: '{diag_actual}')" if diag_actual else "")
                            logger.info(f"🔀 [IF/ELSE] '{cond_card.get('name', 'Condicional')}' ({resolved_target}){diag_suffix} -> {branch_key.upper()}")
                            _save_control_history(
                                current_id,
                                cond_card.get('name') or 'Condicional (IF / ELSE)',
                                f"IF: {resolved_target or cond_card.get('name', 'Condição')} -> {branch_key.upper()}",
                                f"Branch {branch_key.upper()}",
                                f"IF [{cond_detail.get('condition_type', '')}] '{resolved_target}'{diag_suffix} -> {branch_key.upper()}",
                                cond_dur,
                            )
                            in_scoped_control_block = any(
                                isinstance(x, tuple) and x[0] in ("__LOOP_STEP__", "__TRY_CATCH_END__")
                                for x in dynamic_nodes[node_idx:]
                            )
                            if current_id in forced_branch_choices and forced_branch_choices[current_id][0] == branch_key:
                                chosen_branch_path = list(forced_branch_choices[current_id][1])
                                resolved_branch_choices[current_id] = (branch_key, chosen_branch_path)
                                if chosen_branch_path:
                                    dynamic_nodes[node_idx:node_idx] = chosen_branch_path
                            elif in_scoped_control_block:
                                branch_ordered = _collect_branch_nodes(
                                    condition_branches[current_id].get(branch_key, []),
                                    {current_id},
                                )
                                if branch_ordered:
                                    dynamic_nodes[node_idx:node_idx] = branch_ordered
                            else:
                                branch_paths = _expand_branch_paths(
                                    condition_branches[current_id].get(branch_key, []),
                                    {current_id},
                                )
                                if branch_paths:
                                    primary_branch = branch_paths[0]
                                    resolved_branch_choices[current_id] = (branch_key, primary_branch)
                                    dynamic_nodes[node_idx:node_idx] = primary_branch
                                    for alt_branch in branch_paths[1:]:
                                        if total_paths_scheduled < MAX_DYNAMIC_PATHS:
                                            alt_forced = {
                                                **resolved_branch_choices,
                                                current_id: (branch_key, alt_branch),
                                            }
                                            pending_paths.append((next_path_number, list(path_nodes), alt_forced))
                                            next_path_number += 1
                                            total_paths_scheduled += 1
                                else:
                                    logger.info(f"🔀 [IF/ELSE] Branch {branch_key.upper()} has no connected downstream nodes for '{current_id}'.")
                            continue

                        # Runtime LOOP (REPEAT / FOR EACH / WHILE)
                        if current_id in loop_branches:
                            if schedule_id:
                                FlowExecutorService._mark_node_active(
                                    schedule_id,
                                    str(current_id),
                                    replace_node_id=prev_active_node_id,
                                )
                                prev_active_node_id = str(current_id)
                            loop_card = cards.get(current_id) or {}
                            loop_meta = (node_map.get(current_id) or {}).get('data') or {}
                            loop_cfg = (
                                loop_meta.get('loopConfig')
                                or loop_card.get('loopConfig')
                                or (loop_card.get('envData') or {}).get('__loopConfig')
                                or {}
                            )
                            loop_type = str(loop_cfg.get('loopType') or 'repeat_count').lower()
                            state = loop_runtime_state.setdefault(current_id, {'iter': 0, 'items': None})
                            loop_start_t = time.time()
                            should_continue = False

                            if loop_type == 'repeat_count':
                                try:
                                    raw_cnt = FlowExecutorService.replace_vars(str(loop_cfg.get('count') or 3), current_path_vars)
                                    max_count = min(max(int(float(raw_cnt or 0)), 0), 50)
                                except Exception:
                                    max_count = 3
                                should_continue = state['iter'] < max_count
                            elif loop_type == 'for_each':
                                if state['items'] is None:
                                    raw_var = str(loop_cfg.get('itemsVar') or '').strip()
                                    var_name = raw_var[2:-2].strip() if (raw_var.startswith('{{') and raw_var.endswith('}}')) else raw_var
                                    raw_val = _get_path_var(var_name, None)
                                    if raw_val is None:
                                        raw_val = FlowExecutorService.replace_vars(raw_var, current_path_vars)
                                    parsed_items = []
                                    if isinstance(raw_val, list):
                                        parsed_items = raw_val
                                    else:
                                        raw_str = str(raw_val or '').strip()
                                        if raw_str.startswith('['):
                                            try:
                                                loaded_arr = json.loads(raw_str)
                                                if isinstance(loaded_arr, list):
                                                    parsed_items = loaded_arr
                                            except Exception:
                                                parsed_items = []
                                        elif raw_str:
                                            parsed_items = [x.strip() for x in raw_str.split(',') if x.strip()]
                                    state['items'] = parsed_items[:50]
                                items_list = state['items'] or []
                                should_continue = state['iter'] < len(items_list)
                                if should_continue:
                                    cur_item = items_list[state['iter']]
                                    item_var = str(loop_cfg.get('itemVar') or 'loop_item').strip() or 'loop_item'
                                    if isinstance(cur_item, dict):
                                        _set_path_var(item_var, json.dumps(cur_item, ensure_ascii=False))
                                        for k_item, v_item in cur_item.items():
                                            _set_path_var(f"{item_var}.{k_item}", str(v_item))
                                    else:
                                        _set_path_var(item_var, str(cur_item))
                            else:
                                try:
                                    max_iter = min(max(int(loop_cfg.get('maxIterations') or 5), 1), 50)
                                except Exception:
                                    max_iter = 5
                                if state['iter'] < max_iter:
                                    should_continue, _, _ = await _eval_runtime_condition(loop_cfg)

                            loop_dur = int((time.time() - loop_start_t) * 1000)
                            if should_continue:
                                cur_idx = state['iter']
                                state['iter'] += 1
                                _set_path_var('loop_index', str(cur_idx))
                                _set_path_var('loop_iteration', str(cur_idx + 1))
                                logger.info(f"🔁 [LOOP] '{loop_card.get('name', 'Loop')}' Iteration #{cur_idx + 1}")
                                _save_control_history(
                                    current_id,
                                    loop_card.get('name') or 'Laço de Repetição (LOOP)',
                                    f"LOOP #{cur_idx + 1} ({loop_type})",
                                    f"Iteration {cur_idx + 1}",
                                    f"Executing LOOP body (iteration {cur_idx + 1})",
                                    loop_dur,
                                )
                                body_nodes = _collect_branch_nodes(loop_branches[current_id].get('loop', []), set())
                                dynamic_nodes[node_idx:node_idx] = body_nodes + [("__LOOP_STEP__", current_id)]
                            else:
                                logger.info(f"✅ [LOOP] '{loop_card.get('name', 'Loop')}' Finished after {state['iter']} iterations -> DONE")
                                _save_control_history(
                                    current_id,
                                    loop_card.get('name') or 'Laço de Repetição (LOOP)',
                                    f"LOOP DONE ({state['iter']} iterations)",
                                    "Loop Done",
                                    f"LOOP finished after {state['iter']} iterations -> DONE",
                                    loop_dur,
                                )
                                done_nodes = _collect_branch_nodes(loop_branches[current_id].get('done', []), set())
                                if done_nodes:
                                    dynamic_nodes[node_idx:node_idx] = done_nodes
                            continue

                        # Runtime TRY / CATCH Block
                        if current_id in try_catch_branches:
                            if schedule_id:
                                FlowExecutorService._mark_node_active(
                                    schedule_id,
                                    str(current_id),
                                    replace_node_id=prev_active_node_id,
                                )
                                prev_active_node_id = str(current_id)
                            tc_card = cards.get(current_id) or {}
                            logger.info(f"🛡️ [TRY/CATCH] Entering TRY block for '{tc_card.get('name', 'Try/Catch')}'")
                            _save_control_history(
                                current_id,
                                tc_card.get('name') or 'Tratamento de Erro (TRY / CATCH)',
                                "TRY/CATCH: Entering TRY block",
                                "Try Started",
                                "Entering protected TRY flow",
                                0,
                            )
                            try_nodes = _collect_branch_nodes(try_catch_branches[current_id].get('try', []), set())
                            dynamic_nodes[node_idx:node_idx] = try_nodes + [("__TRY_CATCH_END__", current_id, flow_fail_count)]
                            continue

                        last_executed_node_id = current_id

                        is_target_failed = False
                        if failed_node_ids:
                            card_obj = cards.get(str(current_id)) if cards else None
                            c_name = card_obj.get('name') if card_obj else None
                            is_target_failed = (
                                str(current_id) in failed_node_ids
                                or (c_name and str(c_name) in failed_node_ids)
                            )
                            if not is_target_failed and card_obj:
                                e2e_s = card_obj.get('e2eSteps', []) or []
                                api_c = card_obj.get('apiCalls', []) or []
                                step_ids = [str(s.get('id')) for s in (e2e_s + api_c) if isinstance(s, dict) and s.get('id')]
                                if any(sid in failed_node_ids for sid in step_ids):
                                    is_target_failed = True

                        logger.info(f"➡️  [Step] Processing Node: {current_id} (Target Failed: {is_target_failed})")
                        
                        # Skip non-executable start node if present in cardData
                        node_obj_meta = node_map.get(current_id) or {}
                        node_obj_data = node_obj_meta.get('data') if isinstance(node_obj_meta.get('data'), dict) else {}
                        card_candidate = cards.get(current_id) if cards else None
                        cand_name = str((card_candidate.get('name') if isinstance(card_candidate, dict) else None) or node_obj_data.get('name') or '').strip().lower()
                        if (
                            str(current_id).strip().lower() in ('start', 'node_start', 'startnode')
                            or node_obj_meta.get('type') == 'startNode'
                            or node_obj_data.get('nodeType') == 'start'
                            or (isinstance(card_candidate, dict) and card_candidate.get('nodeType') == 'start')
                            or cand_name in ('start', 'início', 'inicio')
                        ):
                            logger.debug(f"⏭️ Skipping start node '{current_id}' during step execution.")
                            continue

                        # Execute Card for this Node
                        card = cards.get(current_id)
                        if card:
                            if schedule_id:
                                FlowExecutorService._mark_node_active(
                                    schedule_id,
                                    str(current_id),
                                    replace_node_id=prev_active_node_id,
                                )
                                prev_active_node_id = str(current_id)
                            api_calls = card.get('apiCalls', [])
                            e2e_steps = card.get('e2eSteps', [])
                            
                            # Combine steps into a unified execution list
                            all_steps = []
                            is_e2e_flow = effective_flow_type in ['e2e', 'mobile', 'web']
                            actual_exec_type = "mobile" if effective_flow_type == 'mobile' else ("web" if effective_flow_type in ['e2e', 'web'] else "api")
                            
                            # Do NOT execute api_calls if this is an E2E node,
                            # because they are mapped APIs from the browser extension.
                            # Manual APIs inside E2E nodes are now added to e2e_steps.
                            node_metadata = next((n for n in nodes if n['id'] == current_id), {})
                            is_e2e_node = node_metadata.get('type') == 'e2e' or len(e2e_steps) > 0
                            
                            if not is_e2e_node:
                                for a in api_calls: all_steps.append({'data': a, 'type': 'api'})

                            for e in e2e_steps:
                                if e.get('type') in ('api_request', 'api_call'):
                                    from app.services.extraction_engine import collect_extract_rules, parse_json_list_field
                                    props = e.get('properties', {}) or {}
                                    headers_val = parse_json_list_field(props.get('headers') if props.get('headers') is not None else e.get('headers'))
                                    params_val = parse_json_list_field(props.get('params') if props.get('params') is not None else e.get('params'))
                                    assertions_val = parse_json_list_field(props.get('assertions') if props.get('assertions') is not None else e.get('assertions'))
                                    extracts_val = collect_extract_rules(props, e)
                                    api_data = {
                                        'id': e.get('id'),
                                        'name': e.get('name', 'API Request (E2E)'),
                                        'method': props.get('method', 'GET'),
                                        'url': props.get('url', ''),
                                        'headers': headers_val,
                                        'params': params_val,
                                        'body': props.get('body', ''),
                                        'assertions': assertions_val,
                                        'parallel': False,
                                        'extracts': extracts_val,
                                        'delay': props.get('delay', 0)
                                    }
                                    all_steps.append({'data': api_data, 'type': 'api'})
                                elif e.get('type') in ['db_query', 'database', 'sql_query']:
                                    all_steps.append({'data': e, 'type': 'db_query'})
                                elif e.get('type') in ['message_queue', 'queue']:
                                    all_steps.append({'data': e, 'type': 'message_queue'})
                                else:
                                    all_steps.append({'data': e, 'type': 'e2e'})

                            db_queries = card.get('dbQueries', []) or card.get('db_queries', []) or card.get('dbSteps', [])
                            for db_q in db_queries:
                                all_steps.append({'data': db_q, 'type': 'db_query'})
                                
                            message_queues = card.get('messageQueues', []) or card.get('message_queues', [])
                            for mq in message_queues:
                                all_steps.append({'data': mq, 'type': 'message_queue'})
                            
                            execution_lock = threading.Lock()

                            # --- Execution Helpers ---
                            async def execute_step_internal(step_entry):
                                nonlocal flow_success_count, flow_fail_count, e2e_executor, path_success
                                if FlowExecutorService._is_execution_cancelled(schedule_id):
                                    logger.info(f"🛑 Execution {schedule_id} cancelled by user. Skipping step.")
                                    path_success = False
                                    return
                                step_data = step_entry['data']
                                step_type = step_entry['type']
                                
                                resp_status = 0
                                resp_reason = "Pending"
                                resp_headers = {}
                                resp_text = ""
                                duration = 0
                                assertion_results = []
                                assertions_passed = True
                                final_error_message = None
                                healed_selector = None
                                headers = {}
                                body = ""
                                url = ""
                                method = ""

                                attempt = 0 # Ensure attempt is defined for all flow types before logging history

                                try:
                                    if step_type in ['db_query', 'database']:
                                        try:
                                            from app.services.database_executor_service import DatabaseExecutorService
                                            method = "SQL"
                                            props = step_data.get('properties', {}) if isinstance(step_data.get('properties'), dict) else {}
                                            raw_conn = step_data.get('connection_string') or step_data.get('connectionString') or props.get('connection_string') or props.get('connectionString') or ""
                                            url_val = FlowExecutorService.replace_vars(raw_conn, current_path_vars) or ""
                                            url = f"db://{url_val}" if url_val else "db://sql-database"
                                            
                                            loop = asyncio.get_event_loop()
                                            import functools
                                            db_func = functools.partial(DatabaseExecutorService.execute_db_step, step_data, current_path_vars)
                                            db_res = await loop.run_in_executor(None, db_func)
                                            
                                            resp_status = db_res['status']
                                            resp_reason = db_res['reason']
                                            resp_text = db_res['text']
                                            duration = db_res['duration']
                                            final_error_message = db_res['error']
                                            assertion_results = db_res['assertions']
                                            assertions_passed = db_res['assertions_passed']
                                            if db_res.get('extracted'):
                                                norm_db_ext = {}
                                                for dk, dv in db_res['extracted'].items():
                                                    ndk = str(dk).strip().upper()
                                                    if ndk and dv is not None:
                                                        norm_db_ext[ndk] = json.dumps(dv, ensure_ascii=False) if isinstance(dv, (dict, list)) else str(dv)
                                                if norm_db_ext:
                                                    with execution_lock:
                                                        final_variables.update(norm_db_ext)
                                                        current_path_vars.update(norm_db_ext)
                                                    from app.services.extraction_engine import persist_extracted_vars
                                                    persist_extracted_vars(norm_db_ext, db=db, product_id=persist_project_id, env_id=env_id)
                                        except Exception as db_err:
                                            logger.error(f"FATAL: DB Execution Error: {str(db_err)}")
                                            resp_status = 500
                                            resp_reason = "DB Error"
                                            resp_text = str(db_err)
                                            final_error_message = str(db_err)
                                    elif step_type == 'message_queue':
                                        try:
                                            from app.services.queue_executor_service import QueueExecutorService
                                            method = "MQ_" + str(step_data.get('broker', 'mq')).upper()
                                            url = step_data.get('queueName', 'topic/queue')
                                            
                                            loop = asyncio.get_event_loop()
                                            import functools
                                            mq_func = functools.partial(QueueExecutorService.execute_queue_step, step_data, current_path_vars)
                                            mq_res = await loop.run_in_executor(None, mq_func)
                                            
                                            resp_status = mq_res['status']
                                            resp_reason = "MQ Success" if resp_status == 200 else "MQ Error"
                                            resp_text = str(mq_res.get('message') or mq_res.get('error') or '')
                                            duration = mq_res['response_time']
                                            final_error_message = mq_res.get('error')
                                            assertion_results = mq_res.get('assertion_results', [])
                                            assertions_passed = mq_res.get('assertions_passed', True)
                                            if mq_res.get('extracted'):
                                                norm_mq_ext = {}
                                                for mk, mv in mq_res['extracted'].items():
                                                    nmk = str(mk).strip().upper()
                                                    if nmk and mv is not None:
                                                        norm_mq_ext[nmk] = json.dumps(mv, ensure_ascii=False) if isinstance(mv, (dict, list)) else str(mv)
                                                if norm_mq_ext:
                                                    with execution_lock:
                                                        final_variables.update(norm_mq_ext)
                                                        current_path_vars.update(norm_mq_ext)
                                                    from app.services.extraction_engine import persist_extracted_vars
                                                    persist_extracted_vars(norm_mq_ext, db=db, product_id=persist_project_id, env_id=env_id)
                                        except Exception as mq_err:
                                            logger.error(f"FATAL: MQ Execution Error: {str(mq_err)}")
                                            resp_status = 500
                                            resp_reason = "MQ Error"
                                            resp_text = str(mq_err)
                                            final_error_message = str(mq_err)
                                    elif step_type == 'e2e':
                                        try:
                                            if not e2e_executor:
                                                if effective_flow_type == 'mobile':
                                                    from app.services.appium_executor_service import AppiumExecutorService
                                                    e2e_executor = AppiumExecutorService()
                                                    e2e_executor.set_variable_context(
                                                        variables=current_path_vars,
                                                        db=db,
                                                        product_id=persist_project_id,
                                                        env_id=env_id,
                                                    )
                                                    await e2e_executor.start(
                                                        video_dir=video_dir if capture_video else None,
                                                        db=db,
                                                        product_id=product_id,
                                                        device_id=device_id,
                                                        allowed_device_ids=mobile_device_ids
                                                    )
                                                else:
                                                    from app.services.playwright_executor_service import PlaywrightExecutorService
                                                    e2e_executor = PlaywrightExecutorService(headless=not visible_execution, proxy_url=dast_proxy_url)
                                                    await e2e_executor.start(video_dir=video_dir if capture_video else None)
                                            elif hasattr(e2e_executor, 'set_variable_context'):
                                                e2e_executor.set_variable_context(
                                                    variables=current_path_vars,
                                                    db=db,
                                                    product_id=persist_project_id,
                                                    env_id=env_id,
                                                )

                                            from app.services.variable_resolver import replace_vars_in_data
                                            e2e_step_type = step_data.get('type')
                                            skip_e2e_keys = {'extracts', 'extractions', 'variable', 'variable_name', 'target_variable', 'var_name'}
                                            if e2e_step_type in ('extract', 'extract_text', 'getText', 'getAttribute'):
                                                skip_e2e_keys.add('value')
                                            resolved_step_data = replace_vars_in_data(copy.deepcopy(step_data), current_path_vars, skip_keys=skip_e2e_keys)
                                            
                                            # Preserve original unresolved properties for healing
                                            resolved_step_data['_original_properties'] = step_data.get('properties', {})
                                            
                                            step_data = resolved_step_data
                                            
                                            # Inject timeout dynamically from Schedule Config (if present)
                                            if global_timeout_ms is not None:
                                                step_data.setdefault('properties', {})['timeout'] = global_timeout_ms
                                            # No step-level retries: steps execute once and fail directly without looping
                                            step_data.setdefault('properties', {})['retries'] = 0
                                            if global_retry_test is not None:
                                                step_data.setdefault('properties', {})['ramp_up'] = global_retry_test

                                            # Sanitize E2E URL for Docker (e.g. localhost -> flow-frontend)
                                            if step_data.get('type') in ('browser', 'open_url', 'url', 'goto', 'navigate') and step_data.get('properties', {}).get('value'):
                                                val = step_data['properties']['value'].strip()
                                                if val and not val.startswith(('http://', 'https://')):
                                                    val = f"http://{val}"
                                                from app.services.url_utils import is_internal_protected_url
                                                if is_internal_protected_url(val):
                                                    raise PermissionError(f"Blocked internal infrastructure URL: {val}")
                                                step_data['properties']['value'] = FlowExecutorService.sanitize_url_for_docker(val)
                                                logger.info(f"      🔗 Sanitize E2E URL: {val} -> {step_data['properties']['value']}")

                                            # Execute real Playwright step
                                            start_time = time.time()
                                            resp = await e2e_executor.execute_step(step_data, capture_screenshot=capture_screenshot, db=db, user_id=user_id)
                                            duration = int((time.time() - start_time) * 1000)
                                            
                                            resp_status = resp['status']
                                            resp_reason = resp['reason']
                                            resp_text = resp['text']
                                            healed_selector = resp.get('healed_selector')

                                            # Propagate and persist extracted / generated variables from UI/Mobile/Web steps
                                            e2e_extracted = {}
                                            if isinstance(resp.get('extracted'), dict):
                                                for ek, ev in resp['extracted'].items():
                                                    nek = str(ek or '').strip().upper()
                                                    if nek and ev is not None:
                                                        e2e_extracted[nek] = json.dumps(ev, ensure_ascii=False) if isinstance(ev, (dict, list)) else str(ev)
                                            elif resp.get('extracted_value') is not None:
                                                e_props = step_data.get('properties') or {}
                                                raw_evar = e_props.get('variable') or e_props.get('variable_name') or e_props.get('target_variable') or e_props.get('var_name') or e_props.get('value') or ''
                                                nek = str(raw_evar).strip().upper()
                                                if nek:
                                                    ev = resp['extracted_value']
                                                    e2e_extracted[nek] = json.dumps(ev, ensure_ascii=False) if isinstance(ev, (dict, list)) else str(ev)
                                            if e2e_extracted and resp_status < 400:
                                                with execution_lock:
                                                    current_path_vars.update(e2e_extracted)
                                                    final_variables.update(e2e_extracted)
                                                from app.services.extraction_engine import persist_extracted_vars
                                                persist_extracted_vars(e2e_extracted, db=db, product_id=persist_project_id, env_id=env_id)
                                            
                                            method = "BROWSER"
                                            url = step_data.get('properties', {}).get('value', '') or step_data.get('properties', {}).get('selector', '')
                                        except Exception as e:
                                            logger.error(f"FATAL: E2E Execution Error: {str(e)}")
                                            resp_status = 500
                                            resp_reason = "E2E Error"
                                            resp_text = str(e)
                                    else:
                                        method = step_data.get('method', 'GET')
                                        url = FlowExecutorService.replace_vars(step_data.get('url', ''), current_path_vars)
                                        
                                        if method == 'PYTHON':
                                            try:
                                                if not e2e_executor:
                                                    from app.services.playwright_executor_service import PlaywrightExecutorService
                                                    e2e_executor = PlaywrightExecutorService(headless=not visible_execution, proxy_url=dast_proxy_url)
                                                    await e2e_executor.start()
                                                resp = await e2e_executor.execute_step(step_data, capture_screenshot=capture_screenshot, db=db, user_id=user_id)
                                                resp_status = resp['status']
                                                resp_reason = resp['reason']
                                                resp_text = resp['text']
                                                healed_selector = resp.get('healed_selector')
                                            except Exception as e:
                                                logger.error(f"FATAL: Playwright Init Error: {str(e)}")
                                                resp_status = 500
                                                resp_reason = "E2E Driver Error"
                                                resp_text = str(e)
                                        else:
                                            # Inject global config (timeout) dynamically from Schedule Config for API steps
                                            # No step-level retries: steps execute once and fail directly without looping
                                            step_data['retries'] = 0
                                            if global_timeout_ms is not None:
                                                step_data['timeout'] = global_timeout_ms

                                            env_base_url = None
                                            for b_key in ('baseUrl', 'BASE_URL', 'baseurl'):
                                                if b_key in current_path_vars:
                                                    b_val = current_path_vars[b_key]
                                                    env_base_url = b_val.get('value') if isinstance(b_val, dict) else str(b_val)
                                                    if env_base_url:
                                                        break
                                            url = ensure_absolute_url(url, base_url=env_base_url)
                                            
                                            # ✅ RE-ENABLED: Normalize URL for Docker internal networking
                                            url = FlowExecutorService.sanitize_url_for_docker(url)
                                            if dast_proxy_url:
                                                url = rewrite_loopback_for_proxy(url, dast_proxy_url)

                                            if FlowExecutorService.is_blocked_domain(url):
                                                logger.warning(f"      ⛔ Skipping Blocked/Ad Domain: {url}")
                                                return
                                            
                                            # --- 1. Headers Reconstruction ---
                                            headers_raw = step_data.get('headers', {})
                                            if isinstance(headers_raw, list):
                                                mapping = {}
                                                for h in headers_raw:
                                                    if isinstance(h, dict):
                                                        k = h.get('key')
                                                        v = h.get('value')
                                                        if k is not None: mapping[k] = v
                                                        else: mapping.update(h)
                                                headers_raw = mapping
                                            
                                            from app.services.variable_resolver import replace_vars_in_data
                                            headers = replace_vars_in_data(headers_raw, current_path_vars)
                                            if not isinstance(headers, dict): headers = {}
                                            headers = {str(k): str(v) for k, v in headers.items() if str(k).lower() not in ['content-length', 'host']} 
                                            
                                            headers_lower = {k.lower(): v for k, v in headers.items()}
                                            if "accept" not in headers_lower:
                                                headers["Accept"] = "*/*"
                                            if "user-agent" not in headers_lower:
                                                headers["User-Agent"] = "Flow-QA-Runner/1.0"
                                            # --- 2. Params Reconstruction (Query String) ---
                                            params_raw = step_data.get('params', {})
                                            if isinstance(params_raw, list):
                                                mapping = {}
                                                for p in params_raw:
                                                    if isinstance(p, dict):
                                                        k = p.get('key')
                                                        v = p.get('value')
                                                        if k is not None: mapping[k] = v
                                                        else: mapping.update(p)
                                                params_raw = mapping
                                            
                                            params = replace_vars_in_data(params_raw, current_path_vars)
                                            if not isinstance(params, dict): params = {}
                                            params = {str(k): str(v) for k, v in params.items() if v is not None}

                                            # --- 3. Body Reconstruction ---
                                            body_raw = step_data.get('body', '')
                                            if isinstance(body_raw, (dict, list)):
                                                body_json_str = json.dumps(body_raw)
                                                body = FlowExecutorService.replace_vars(body_json_str, current_path_vars)
                                            else:
                                                body = FlowExecutorService.replace_vars(str(body_raw), current_path_vars)
                                            
                                            if body is None: body = ""

                                            ct_key = next((k for k in headers.keys() if k.lower() == 'content-type'), None)
                                            body_is_urlencoded = isinstance(body, str) and ('=' in body or '&' in body) and not body.strip().startswith('{')
                                            
                                            if ct_key and 'multipart/form-data' in str(headers[ct_key]).lower() and body_is_urlencoded:
                                                headers[ct_key] = 'application/x-www-form-urlencoded'
                                            
                                            if 'auth/login' in url and body_is_urlencoded:
                                                if not ct_key: headers['Content-Type'] = 'application/x-www-form-urlencoded'
                                                elif 'json' in headers[ct_key]: headers[ct_key] = 'application/x-www-form-urlencoded'

                                            # --- 3. Delay Handling ---
                                            delay_val = step_data.get('delay')
                                            if delay_val:
                                                try:
                                                    # Handle millisecond strings or ints
                                                    if isinstance(delay_val, str):
                                                        # Remove 'ms' if exists, then cast
                                                        clean_delay = re.sub(r'[^0-9.]', '', str(delay_val))
                                                        delay_ms = float(clean_delay) if clean_delay else 0
                                                    else:
                                                        delay_ms = float(delay_val)
                                                    
                                                    if delay_ms > 0:
                                                        logger.info(f"      ⏳ Delay specified: waiting {delay_ms}ms")
                                                        await asyncio.sleep(delay_ms / 1000.0)
                                                except Exception as de:
                                                    logger.warning(f"      ⚠️ Invalid delay value '{delay_val}': {de}")

                                            try:
                                                cache_ttl_minutes = int(step_data.get('cacheTTL', 0) or 0)
                                            except ValueError:
                                                cache_ttl_minutes = 0

                                            cached_run = None
                                            
                                            if cache_ttl_minutes > 0 and not dast_proxy_url:
                                                from app.models.api_test_history_models import ApiExecutionHistory
                                                from sqlalchemy import desc, func
                                                from datetime import timedelta
                                                import datetime
                                                
                                                # Depending on timezone configuration, func.now() or datetime.now(datetime.timezone.utc) could be used
                                                time_threshold = func.now() - timedelta(minutes=cache_ttl_minutes)
                                                cached_run = db.query(ApiExecutionHistory).filter(
                                                    ApiExecutionHistory.api_id == str(step_data.get('id')),
                                                    ApiExecutionHistory.environment_id == env_id,
                                                    ApiExecutionHistory.error_message == None,
                                                    ApiExecutionHistory.status_text != 'OK (Cached)',
                                                    ApiExecutionHistory.created_at >= time_threshold
                                                ).order_by(desc(ApiExecutionHistory.created_at)).first()
                                                
                                            max_retries = int(step_data.get('retries', 0))
                                            for attempt in range(max_retries + 1):
                                                final_error_message = None
                                                try:
                                                    if cached_run:
                                                        logger.info(f"      ♻️ CACHE HIT: Skipping HTTP request for API {step_data.get('name', step_data.get('id'))} (Valid for {cache_ttl_minutes}m)")
                                                        resp_status = cached_run.status_code
                                                        resp_reason = "OK (Cached)"
                                                        resp_headers = cached_run.response_headers or {}
                                                        resp_text = cached_run.response_body or ""
                                                        duration = cached_run.response_time or 0
                                                        try:
                                                            import json as _json
                                                            resp_json = _json.loads(resp_text) if resp_text else None
                                                        except Exception:
                                                            resp_json = None
                                                        step_data['_was_cached'] = True
                                                    else:
                                                        start_time = time.time()
                                                        api_timeout = float(step_data.get('timeout', 30000)) / 1000.0
                                                        
                                                        verify_ssl = step_data.get('verifySSL', step_data.get('verify_ssl', True))
                                                        if isinstance(verify_ssl, str):
                                                            verify_ssl = verify_ssl.lower() not in ('false', '0', 'no')
                                                        if dast_proxy_url:
                                                            verify_ssl = False
                                                            from app.services.dast_service import DastService
                                                            DastService.record_target_origin(schedule_id, url)
                                                            DastService.record_auth_headers(schedule_id, url, headers)

                                                        loop = asyncio.get_event_loop()
                                                        import functools
                                                        request_func = functools.partial(
                                                            flow_session.request, method, url,
                                                            headers=headers, data=body, params=params,
                                                            timeout=api_timeout, verify=verify_ssl
                                                        )
                                                        resp = await loop.run_in_executor(None, request_func)
                                                        
                                                        duration = int((time.time() - start_time) * 1000)
                                                        resp_status = resp.status_code
                                                        resp_reason = resp.reason
                                                        resp_headers = dict(resp.headers)
                                                        resp_text = resp.text
                                                        
                                                        try:
                                                            resp_json = resp.json()
                                                        except ValueError:
                                                            resp_json = None

                                                    # --- Assertions (delegated to assertion_engine) ---
                                                    from app.services.variable_resolver import replace_vars_in_data
                                                    assertions_raw = step_data.get('assertions', [])
                                                    resolved_assertions = replace_vars_in_data(assertions_raw, current_path_vars) if assertions_raw else []
                                                    has_status_assertion = any(
                                                        (a.get('source') or a.get('type') or '').lower() in ('statuscode', 'status', 'status_code')
                                                        for a in resolved_assertions if isinstance(a, dict)
                                                    )
                                                    if resolved_assertions:
                                                        assertion_results, assertions_passed = evaluate_all_assertions(
                                                            resolved_assertions, resp_status, resp_headers,
                                                            resp_json, resp_text, duration
                                                        )
                                                    else:
                                                        assertions_passed = True

                                                    if step_data.get('assertions') and not assertions_passed:
                                                        final_error_message = "Assertions Failed"
                                                    elif resp_status >= 400 and not (has_status_assertion and assertions_passed):
                                                        final_error_message = f"HTTP Error {resp_status}"
                                                    elif resp_status == 0:
                                                        final_error_message = "Step Timeout/Incomplete"

                                                    if not final_error_message:
                                                        break # Success
                                                    else:
                                                        if attempt < max_retries:
                                                            logger.info(f"      🔄 Retrying API {step_data.get('name')} (Attempt {attempt+1}/{max_retries})")
                                                            await asyncio.sleep(1) # simple backoff
                                                except Exception as req_ex:
                                                    logger.error(f"Request failed: {req_ex}")
                                                    resp_status = 500
                                                    final_error_message = str(req_ex)
                                                    if attempt < max_retries:
                                                        logger.info(f"      🔄 Retrying API {step_data.get('name')} due to exception (Attempt {attempt+1}/{max_retries})")
                                                        await asyncio.sleep(1)
                                                        
                                            # --- Extraction (delegated to extraction_engine) ---
                                            from app.services.extraction_engine import collect_extract_rules
                                            extracts = collect_extract_rules(step_data)
                                            step_api_id = str(step_data.get('id') or '')
                                            if step_api_id:
                                                for v_key, v_entry in list(current_path_vars.items()):
                                                    if isinstance(v_entry, dict) and v_entry.get('type') == 'json' and v_entry.get('json_path') and str(v_entry.get('api_id') or '') == step_api_id:
                                                        extracts.append({'source': 'body', 'property': v_entry['json_path'], 'variable': v_key})
                                            if extracts and not final_error_message:
                                                extracted = process_extractions(
                                                    extracts, resp_headers, resp_json,
                                                    current_path_vars, lock=execution_lock,
                                                    db=db, product_id=persist_project_id, env_id=env_id,
                                                    resp_status=resp_status, resp_text=resp_text
                                                )
                                                final_variables.update(extracted)
                                except Exception as outer_ex:
                                    logger.error(f"Unhandled execution error: {outer_ex}")
                                    if not final_error_message:
                                        final_error_message = str(outer_ex)

                                # --- Global Error Check ---
                                # Guarantee that ANY step returning an error status (without a passing status assertion) is flagged as a failure
                                has_status_assert_outer = any(
                                    (a.get('source') or a.get('type') or '').lower() in ('statuscode', 'status', 'status_code')
                                    for a in (step_data.get('assertions') or []) if isinstance(a, dict)
                                )
                                if not final_error_message and resp_status >= 400 and not (has_status_assert_outer and assertions_passed):
                                    final_error_message = resp_text if resp_text else f"Execution Failed with status {resp_status}: {resp_reason}"

                                with execution_lock:
                                    if final_error_message: 
                                        # Fail-Fast: Interrupt path on ANY primary step failure
                                        path_success = False
                                        flow_fail_count += 1
                                        logger.error(f"        ❌ Step failed: {final_error_message}. "
                                                     f"Type: {flow_type}. Node: {current_id}. Interrupting execution.")
                                    else: 
                                        flow_success_count += 1

                                base_api_name = step_data.get('name') or "Step"
                                if step_data.get('_was_cached'):
                                    base_api_name += " (CACHED)"
                                if attempt > 0:
                                    base_api_name += f":::RETRIES:::{attempt}"

                                try:
                                    resolved_retry = current_session_retry_count
                                    if effective_flow_type == 'mobile' and e2e_executor and '[Device:' not in str(resp_text or ''):
                                        _acq = getattr(e2e_executor, '_acquired_device_info', None) or {}
                                        _dev_obj = _acq.get('device')
                                        _dev_lbl = (getattr(_dev_obj, 'label', None) or _acq.get('device_name') or (getattr(e2e_executor, '_settings', {}) or {}).get('device_name') or '').strip()
                                        if _dev_lbl:
                                            resp_text = f"{resp_text or ''} [Device: {_dev_lbl}]".strip()

                                    hist = ExecutionHistoryCreate(
                                        batch_id=batch_id,
                                        api_id=str(step_data.get('id')),
                                        api_name=base_api_name,
                                        project_id=p_id or product_id, # Use Feature ID, fallback to Product ID
                                        flow_id=flow_meta['id'],
                                        node_id=current_id,
                                        schedule_id=schedule_id,
                                        feature_name=feature_name,
                                        node_name=card.get('name'),
                                        method=method,
                                        url=url,
                                        request_headers=headers,
                                        request_body=body,
                                        status_code=resp_status,
                                        response_body=resp_text,
                                        response_time=duration,
                                        environment_id=env_id,
                                        error_message=final_error_message,
                                        assertions=assertion_results,
                                        healed_selector=healed_selector,
                                        execution_type=actual_exec_type,
                                        retry_count=resolved_retry
                                    )
                                    
                                    # The main action step (e.g., Click, Type) is appended FIRST
                                    with execution_lock:
                                        history_buffer.append(hist)
                                except Exception as hist_create_err:
                                    logger.error(f"Error creating ExecutionHistoryCreate for step: {hist_create_err}")
                                
                                # Fetch any background HTTP requests intercepted by the browser during this step
                                # We append them AFTER the main step so the sequence makes sense (Action -> Resulting Requests)
                                if step_type == 'e2e' and e2e_executor:
                                    intercepted = e2e_executor.pop_captured_requests()
                                    seen_bg = set()
                                    for req in intercepted:
                                        bg_key = (req['method'], req['url'])
                                        if bg_key in seen_bg:
                                            continue
                                        seen_bg.add(bg_key)

                                        bg_hist = ExecutionHistoryCreate(
                                            batch_id=batch_id,
                                            api_id=None,
                                            api_name=f"{req['method']} {(req['url'][:40] + '...') if len(req['url']) > 40 else req['url']}",
                                            project_id=p_id or product_id,
                                            flow_id=flow_meta['id'],
                                            node_id=current_id,
                                            schedule_id=schedule_id,
                                            feature_name=feature_name,
                                            node_name=card.get('name'),
                                            method=req['method'],
                                            url=req['url'],
                                            status_code=req['status'],
                                            response_body="", 
                                            response_time=req['duration_ms'],
                                            environment_id=env_id,
                                            error_message=f"HTTP Error {req['status']}" if req['status'] >= 400 else None,
                                            assertions=None,
                                            execution_type=actual_exec_type,
                                            retry_count=current_session_retry_count
                                        )
                                        with execution_lock:
                                            history_buffer.append(bg_hist)
                                        
                                        # Visually count intercepted requests for suite metrics (optional, avoids '0 steps' visual bug)
                                        with execution_lock:
                                            if req['status'] >= 400:
                                                flow_fail_count += 1
                                                # We no longer set path_success = False here for background requests
                                                # This prevents silent aborts when analytics/favicons fail in E2E tests
                                            else:
                                                flow_success_count += 1

                            # --- Execution Loop ---
                            try:
                                # --- HIBRID EXECUTION: Group contiguous parallel blocks ---
                                i = 0
                                while i < len(all_steps):
                                    if not path_success: break
                                    
                                    step_entry = all_steps[i]
                                    is_parallel_step = step_entry['data'].get('parallel', False)
                                    
                                    if is_parallel_step:
                                        # Gather contiguous parallel steps
                                        parallel_batch = []
                                        while i < len(all_steps) and all_steps[i]['data'].get('parallel', False):
                                            parallel_batch.append(all_steps[i])
                                            i += 1
                                        
                                        logger.info(f"      ⚡ PARALLEL BATCH: Running {len(parallel_batch)} steps for Node {current_id}")
                                        await asyncio.gather(*(execute_step_internal(step) for step in parallel_batch))
                                        
                                        # Save history after batch
                                        if history_buffer:
                                            HistoryService.save_batch(db, history_buffer, user_id)
                                            history_buffer.clear()
                                    else:
                                        # Sequential Step
                                        logger.info(f"      ▶️ SEQUENTIAL STEP: Running 1 step for Node {current_id}")
                                        await execute_step_internal(step_entry)
                                        i += 1
                                        
                                        # Save history after each step for real-time monitor
                                        if history_buffer:
                                            HistoryService.save_batch(db, history_buffer, user_id)
                                            history_buffer.clear()
                                            
                                        if not path_success: break
                            except Exception as loop_ex:
                                logger.error(f"Critical error in execution loop: {loop_ex}")

                    if prev_active_node_id:
                        FlowExecutorService._mark_node_inactive(schedule_id, prev_active_node_id)
                        prev_active_node_id = None

                    # Finalize Video Recording PER PATH
                    if e2e_executor:
                        try:
                            logger.info(f"⏳ Waiting 1s for video to capture final state (Scenario {path_number})...")
                            await asyncio.sleep(1)
                            
                            # Catch lingering API calls right before we tear down the browser
                            final_intercepted = e2e_executor.pop_captured_requests()
                            if final_intercepted:
                                final_buffer = []
                                for req in final_intercepted:
                                    bg_hist = ExecutionHistoryCreate(
                                        batch_id=batch_id,
                                        api_id=None,
                                        api_name=f"{req['method']} {(req['url'][:40] + '...') if len(req['url']) > 40 else req['url']}",
                                        project_id=p_id or product_id,
                                        flow_id=flow_meta['id'],
                                        node_id=None,
                                        schedule_id=schedule_id,
                                        feature_name=feature_name,
                                        node_name="Finalização (Background)",
                                        method=req['method'],
                                        url=req['url'],
                                        status_code=req['status'],
                                        response_body="", 
                                        response_time=req['duration_ms'],
                                        environment_id=env_id,
                                        error_message=f"HTTP Error {req['status']}" if req['status'] >= 400 else None,
                                        assertions=None,
                                        execution_type=actual_exec_type,
                                        retry_count=current_session_retry_count
                                    )
                                    final_buffer.append(bg_hist)
                                HistoryService.save_batch(db, final_buffer, user_id)
                                
                            trace_path = f"{video_dir}/trace_{path_number}.zip" if capture_video else None
                            if effective_flow_type == 'mobile':
                                if capture_video:
                                    await e2e_executor.stop_screen_recording()
                            else:
                                if dast_proxy_url and hasattr(e2e_executor, 'get_visited_origins'):
                                    from app.services.dast_service import DastService
                                    for origin in e2e_executor.get_visited_origins():
                                        DastService.record_target_origin(schedule_id, origin)
                                    if hasattr(e2e_executor, 'get_auth_headers'):
                                        for auth_origin, auth_hdrs in e2e_executor.get_auth_headers().items():
                                            DastService.record_auth_headers(schedule_id, auth_origin, auth_hdrs)
                                await e2e_executor.stop(trace_path=trace_path)
                            
                            # Pequeno delay adicional para garantir que o SO finalizou a gravação do arquivo (Playwright rename/flush)
                            await asyncio.sleep(0.5)
                            
                            if os.path.exists(video_dir):
                                import glob
                                videos_files = glob.glob(os.path.join(video_dir, '*.[wm][pe][b4]*'))
                                if videos_files:
                                    latest_file = max(videos_files, key=os.path.getctime)
                                    video_name = os.path.basename(latest_file)
                                    video_url = f"/videos/{batch_id}/{video_name}"
                                    logger.info(f"✅ Video Path {path_number} recorded successfully: {video_url}")
                                    HistoryService.update_video_url_by_batch(db, batch_id, video_url)
                        except Exception as ve:
                            logger.warning(f"Video finalize failed for path: {ve}")
                        finally:
                            if effective_flow_type != 'mobile':
                                e2e_executor = None

                while pending_paths:
                    p_num, p_nodes, p_forced = pending_paths.pop(0)
                    if FlowExecutorService._is_execution_cancelled(schedule_id):
                        logger.info(f"🛑 Execution {schedule_id} cancelled by user. Stopping before path {p_num}.")
                        break
                    try:
                        await _execute_path_entry(p_num, p_nodes, p_forced)
                    except Exception as path_err:
                        import traceback as _tb
                        logger.error(f"❌ [PATH {p_num}] Unhandled error in scenario path: {path_err}\n{_tb.format_exc()}")
                        flow_fail_count += 1
                        flow_failed = True
                        FlowExecutorService._clear_active_nodes(schedule_id)
                        try:
                            db.rollback()
                        except Exception:
                            pass
                        try:
                            actual_exec_type = "mobile" if effective_flow_type == 'mobile' else ("web" if effective_flow_type in ['e2e', 'web'] else "api")
                            err_hist = ExecutionHistoryCreate(
                                batch_id=f"{base_batch_id}_path_{p_num}",
                                api_id="path_error",
                                api_name=f"Scenario Path {p_num} Error"[:255],
                                project_id=p_id or product_id,
                                flow_id=flow_meta.get('id'),
                                node_id=None,
                                schedule_id=schedule_id,
                                feature_name=str(feature_name)[:255] if feature_name is not None else None,
                                node_name=str(feature_name)[:255] if feature_name is not None else None,
                                method=actual_exec_type.upper(),
                                url="",
                                status_code=500,
                                status_text="Path Error",
                                response_body=str(path_err)[:1000],
                                error_message=str(path_err)[:1000],
                                response_time=0,
                                environment_id=env_id,
                                execution_type=actual_exec_type,
                                retry_count=current_session_retry_count,
                            )
                            HistoryService.save_batch(db, [err_hist], user_id)
                        except Exception as hist_save_err:
                            logger.warning(f"Could not save path error history for path {p_num}: {hist_save_err}")
                        if effective_flow_type != 'mobile' and e2e_executor:
                            try:
                                await e2e_executor.stop()
                            except Exception:
                                pass
                            e2e_executor = None

            # asyncio.run() is thread-safe in Python 3.7+ and creates its own
            # isolated event loop per call — safe to call from multiple threads.
            async def run_paths_wrapper():
                nonlocal e2e_executor
                try:
                    await run_paths()
                finally:
                    FlowExecutorService._clear_active_nodes(schedule_id)
                    FlowExecutorService.clear_if_pause_state(schedule_id)
                    FlowExecutorService.set_pause_on_if_flag(schedule_id, False)
                    if e2e_executor:
                        try:
                            logger.info(f"🛑 Stopping {effective_flow_type} executor session after all paths completed.")
                            await e2e_executor.stop()
                        except Exception as stop_err:
                            logger.warning(f"Error stopping executor: {stop_err}")
                        e2e_executor = None

            asyncio.run(run_paths_wrapper())

            # Update the original variables_dict with the extracted results
            variables_dict.update(final_variables)

            # Any remaining history (usually none as it is saved in loop)
            if history_buffer:
                HistoryService.save_batch(db, history_buffer, user_id)
                history_buffer.clear()

            # Ensure scheduled executions never end with 0 history rows if a flow had no executable steps
            if schedule_id and flow_success_count == 0 and flow_fail_count == 0 and not failed_item_ids:
                actual_exec_type = "mobile" if effective_flow_type == 'mobile' else ("web" if effective_flow_type in ['e2e', 'web'] else "api")
                empty_hist = ExecutionHistoryCreate(
                    batch_id=f"{base_batch_id}_path_1",
                    api_id="empty_flow",
                    api_name="Nenhum passo configurado no fluxo",
                    project_id=p_id or product_id,
                    flow_id=flow_meta.get('id'),
                    node_id="start",
                    schedule_id=schedule_id,
                    feature_name=feature_name,
                    node_name=feature_name,
                    method=actual_exec_type.upper(),
                    url="",
                    status_code=0,
                    status_text="Empty Flow",
                    response_body="",
                    response_time=0,
                    environment_id=env_id,
                    error_message="Nenhum passo de teste (API ou E2E) configurado nos nós deste fluxo.",
                    assertions=None,
                    execution_type=actual_exec_type,
                    retry_count=current_session_retry_count
                )
                HistoryService.save_batch(db, [empty_hist], user_id)
                flow_fail_count = 1

            # Remove superseded failed history rows when a retry execution succeeds
            if failed_item_ids and flow_fail_count == 0 and flow_success_count > 0:
                try:
                    clean_retry_ids = [int(x) for x in failed_item_ids if str(x).isdigit()]
                    if clean_retry_ids:
                        for HM in (MobileExecutionHistory, WebExecutionHistory, ApiExecutionHistory):
                            deleted = db.query(HM).filter(HM.id.in_(clean_retry_ids)).delete(synchronize_session=False)
                            if deleted:
                                logger.info(f"🧹 [RETRY CLEANUP] Removed {deleted} superseded failed row(s) from {HM.__tablename__}: {clean_retry_ids}")
                        db.commit()
                except Exception as cleanup_err:
                    logger.warning(f"⚠️ [RETRY CLEANUP] Could not remove superseded failed rows: {cleanup_err}")

            return flow_success_count, flow_fail_count

        except Exception as e:
            logger.error(f"Error executing flow {flow_meta['id']}: {e}")
            import traceback
            traceback.print_exc()
            if history_buffer:
                try:
                    HistoryService.save_batch(db, history_buffer, user_id)
                    history_buffer.clear()
                except Exception:
                    pass
            db.rollback()
            return flow_success_count, max(flow_fail_count, 1)

    @staticmethod
    def _select_executable_flow(flows: list, target_type: str):
        """
        Selects the best flow for execution from a feature's flows list.
        Prefers a flow matching target_type that actually has steps_count > 0.
        If all matching flows have 0 steps (e.g., an empty 'Fluxo API' auto-created alongside a recorded 'Fluxo Front'),
        falls back to any flow in the feature that has steps_count > 0.
        """
        if not flows:
            return None, target_type

        def matches_flow_type(f_item, t_type):
            ft = f_item.get('flow_type')
            if not ft:
                return True
            if t_type == 'mobile':
                return ft in ['mobile', 'e2e']
            if t_type in ['e2e', 'web']:
                return ft in ['e2e', 'web']
            return ft == t_type

        typed_flows = [f for f in flows if matches_flow_type(f, target_type)]
        typed_with_steps = [f for f in typed_flows if (f.get('steps_count') or 0) > 0]
        if typed_with_steps:
            chosen = typed_with_steps[0]
            return chosen, chosen.get('flow_type') or target_type

        any_with_steps = [f for f in flows if (f.get('steps_count') or 0) > 0]
        if any_with_steps:
            chosen = any_with_steps[0]
            resolved_type = chosen.get('flow_type') or target_type
            logger.info(
                f"ℹ️  Flow of type '{target_type}' has 0 steps; auto-switching to flow '{chosen.get('name')}' "
                f"(ID: {chosen.get('id')}, Type: {resolved_type}, Steps: {chosen.get('steps_count')})."
            )
            return chosen, resolved_type

        if typed_flows:
            return typed_flows[0], typed_flows[0].get('flow_type') or target_type
        return flows[0], flows[0].get('flow_type') or target_type

    @staticmethod
    def get_merged_variables(db: Session, product_id: int, env_id: int):
        from app.services.environment_service import EnvironmentService
        from app.models.environment_model import Environment
        from app.models.variable_model import Variable
        from app.models.product_models import ProductModel
        
        logger.info(f"🔍 [get_merged_variables] Fetching vars for Product: {product_id}, Env: {env_id}")
        
        env_obj = None
        if env_id:
            env_obj = db.query(Environment).filter(Environment.id == env_id).first()
        else:
            envs = EnvironmentService.get_by_project(db, product_id)
            if envs:
                env_obj = envs[0]
                env_id = env_obj.id
                logger.warning(f"    ⚠️ No Environment selected (Scheduled?). Fallback to First Env: {env_obj.name} (ID: {env_obj.id})")

        project_ids = [product_id] if product_id else []
        if product_id:
            prod = db.query(ProductModel).filter(ProductModel.id == product_id).first()
            if prod and getattr(prod, 'team_id', None) and prod.team_id not in project_ids:
                project_ids.append(prod.team_id)
        if env_obj and env_obj.project_id and env_obj.project_id not in project_ids:
            project_ids.append(env_obj.project_id)

        global_vars = db.query(Variable).filter(
            Variable.project_id.in_(project_ids),
            Variable.environment_id.is_(None)
        ).order_by(Variable.id.asc()).all() if project_ids else []
        logger.info(f"    found {len(global_vars)} global vars")
        
        env_vars = []
        if env_id:
            env_vars = db.query(Variable).filter(
                Variable.environment_id == env_id
            ).order_by(Variable.id.asc()).all()
            logger.info(f"    found {len(env_vars)} env vars for env_id {env_id}")

        variables = {}
        # Seed baseUrl / BASE_URL from Environment.base_url if present
        if env_obj and getattr(env_obj, "base_url", None):
            clean_base = env_obj.base_url.strip().rstrip('/')
            if clean_base:
                for b_key in ("baseUrl", "BASE_URL", "baseurl"):
                    variables[b_key] = {
                        "name": b_key,
                        "value": clean_base,
                        "type": "static",
                        "faker_type": None,
                        "faker_options": {}
                    }

        for v in global_vars:
            variables[v.name] = {
                "name": v.name,
                "value": v.value,
                "type": getattr(v, "type", "static"),
                "faker_type": getattr(v, "faker_type", None),
                "faker_options": getattr(v, "faker_options", {}),
                "api_id": getattr(v, "api_id", None),
                "json_path": getattr(v, "json_path", None),
            }
            
        for v in env_vars:
            variables[v.name] = {
                "name": v.name,
                "value": v.value,
                "type": getattr(v, "type", "static"),
                "faker_type": getattr(v, "faker_type", None),
                "faker_options": getattr(v, "faker_options", {}),
                "api_id": getattr(v, "api_id", None),
                "json_path": getattr(v, "json_path", None),
            }
            
        logger.info(f"    ✅ Total Merged Variables: {len(variables)} keys: {list(variables.keys())}")
        return variables

    @staticmethod
    def execute_feature_group(db: Session, feature_id: int, env_id: int, company_id: int, schedule_id: int = None, user_id: int = 1, max_concurrency: int = None, flow_type: str = 'api', capture_video: bool = False, capture_screenshot: bool = False, visible_execution: bool = False, dataset_row: dict = None, failed_item_ids: list = None, mobile_parallel_mode: str = 'distribute', mobile_device_ids: list = None):
        """
        Executes all flows within a specific feature.
        """
        from app.services.feature_service import FeatureService
        
        feature = FeatureService.get_by_id(db, feature_id, company_id)
        if not feature:
            logger.error(f"Feature {feature_id} not found")
            return 0, 0

        # Resolve fallback env if none provided
        if not env_id:
            from app.services.environment_service import EnvironmentService
            envs = EnvironmentService.get_by_project(db, feature.product_id)
            if envs:
                fallback_env = envs[0]
                env_id = fallback_env.id
                logger.info(f"    ⚠️ No Environment selected for Feature. Fallback to First Env: {fallback_env.name} (ID: {fallback_env.id})")

        # list_by_project actually returns flows for a "feature" (project in old naming)
        definitive_only = FlowService.is_definitive_only_schedule(db, schedule_id)
        flows = FlowService.list_by_project(db, feature.id, company_id, definitive_only=definitive_only)
        variables = FlowExecutorService.get_merged_variables(db, feature.product_id, env_id)

        success_count = 0
        fail_count = 0

        logger.info(f"🚀 Executing Feature Group: {feature.name} (ID: {feature.id})")

        # FIX: Select the latest flow with executable steps
        if flows:
            latest_flow, resolved_flow_type = FlowExecutorService._select_executable_flow(flows, flow_type)
            if resolved_flow_type and resolved_flow_type != flow_type:
                flow_type = resolved_flow_type
                if schedule_id:
                    try:
                        from app.models.schedule_models import ScheduleModel
                        sched = db.query(ScheduleModel).filter(ScheduleModel.id == schedule_id).first()
                        if sched and sched.type == 'feature':
                            sched.flow_type = resolved_flow_type
                            db.commit()
                    except Exception as sched_upd_err:
                        logger.warning(f"Could not update schedule.flow_type to {resolved_flow_type}: {sched_upd_err}")

            if len(flows) > 1:
                logger.info(f"ℹ️  Selecting flow '{latest_flow.get('name')}' (ID: {latest_flow.get('id')}, Type: {latest_flow.get('flow_type')}) for execution.")
            
            # Worker function for parallel execution of the same feature
            def process_feature_run(idx, target_device_id=None):
                f_success = 0
                f_fail = 0
                thread_db = SessionLocal()
                start_t = time.time()
                try:
                    logger.info(f"  📂 [PARALLEL] Feature Run {idx+1}/{max_workers} STARTED: {feature.name} (ID: {feature.id}, device_id={target_device_id}) at t={start_t:.2f}")
                    s, f = FlowExecutorService.execute_flow_logic(
                        thread_db, latest_flow, feature.product_id, env_id, company_id, 
                        copy.deepcopy(variables), feature_name=feature.name, schedule_id=schedule_id, 
                        user_id=user_id, capture_video=capture_video, capture_screenshot=capture_screenshot, 
                        flow_type=flow_type, visible_execution=visible_execution, dataset_row=dataset_row,
                        failed_item_ids=failed_item_ids, device_id=target_device_id,
                        mobile_parallel_mode=mobile_parallel_mode, mobile_device_ids=mobile_device_ids,
                        max_concurrency=max_concurrency
                    )
                    f_success = s
                    f_fail = f
                except Exception as feat_ex:
                    logger.error(f"Failed to process feature {feature.id} run {idx+1}: {feat_ex}")
                    import traceback; traceback.print_exc()
                    f_fail = 1
                finally:
                    thread_db.close()
                    elapsed = time.time() - start_t
                    logger.info(f"  ✅ [PARALLEL] Feature Run {idx+1}/{max_workers} DONE in {elapsed:.1f}s")
                return f_success, f_fail

            if flow_type == 'mobile' and mobile_parallel_mode == 'replicate':
                target_devices = FlowExecutorService._resolve_mobile_device_targets(
                    db, feature.product_id, max_concurrency=max_concurrency,
                    mobile_parallel_mode=mobile_parallel_mode, mobile_device_ids=mobile_device_ids
                )
                max_workers = max(1, len(target_devices))
                if max_workers > 1:
                    logger.info(f"📱 [MOBILE REPLICATE] Running feature {feature.name} on {max_workers} device(s): {target_devices}")
                    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
                        full_results = list(executor.map(lambda i: process_feature_run(i, target_devices[i]), range(max_workers)))
                    for s, f in full_results:
                        success_count += s
                        fail_count += f
                else:
                    s, f = FlowExecutorService.execute_flow_logic(
                        db, latest_flow, feature.product_id, env_id, company_id, variables,
                        feature_name=feature.name, schedule_id=schedule_id, user_id=user_id,
                        capture_video=capture_video, capture_screenshot=capture_screenshot,
                        flow_type=flow_type, visible_execution=visible_execution,
                        dataset_row=dataset_row, failed_item_ids=failed_item_ids,
                        device_id=target_devices[0] if target_devices else None,
                        mobile_parallel_mode=mobile_parallel_mode, mobile_device_ids=mobile_device_ids,
                        max_concurrency=max_concurrency
                    )
                    success_count += s
                    fail_count += f
            elif flow_type == 'mobile':
                s, f = FlowExecutorService.execute_flow_logic(
                    db, latest_flow, feature.product_id, env_id, company_id, variables,
                    feature_name=feature.name, schedule_id=schedule_id, user_id=user_id,
                    capture_video=capture_video, capture_screenshot=capture_screenshot,
                    flow_type=flow_type, visible_execution=visible_execution,
                    dataset_row=dataset_row, failed_item_ids=failed_item_ids,
                    mobile_parallel_mode=mobile_parallel_mode, mobile_device_ids=mobile_device_ids,
                    max_concurrency=max_concurrency
                )
                success_count += s
                fail_count += f
            else:
                max_workers = max_concurrency if max_concurrency else 1
                if max_workers > 1:
                    logger.info(f"🚀 [PARALLEL] Starting {max_workers} parallel runs for feature {feature.name}")
                    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
                        full_results = list(executor.map(process_feature_run, range(max_workers)))
                    for s, f in full_results:
                        success_count += s
                        fail_count += f
                else:
                    s, f = FlowExecutorService.execute_flow_logic(db, latest_flow, feature.product_id, env_id, company_id, variables, feature_name=feature.name, schedule_id=schedule_id, user_id=user_id, capture_video=capture_video, capture_screenshot=capture_screenshot, flow_type=flow_type, visible_execution=visible_execution, dataset_row=dataset_row, failed_item_ids=failed_item_ids)
                    success_count += s
                    fail_count += f
        else:
            logger.warning(f"No flows found for feature {feature.id}")
        
        return success_count, fail_count

    @staticmethod
    def execute_flow(db: Session, flow_id: str, env_id: int, company_id: int, schedule_id: int = None, user_id: int = 1, flow_type: str = 'api', capture_video: bool = False, capture_screenshot: bool = False, visible_execution: bool = False, dataset_row: dict = None, failed_item_ids: list = None):
        # We route directly to execute_flow_by_id
        return FlowExecutorService.execute_flow_by_id(db, flow_id, env_id, company_id, schedule_id, user_id, 1, flow_type, capture_video, capture_screenshot, visible_execution, dataset_row, failed_item_ids=failed_item_ids)

    @staticmethod
    def execute_flow_by_id(db: Session, flow_id: str, env_id: int, company_id: int, schedule_id: int = None, user_id: int = 1, max_concurrency: int = None, flow_type: str = 'api', capture_video: bool = False, capture_screenshot: bool = False, visible_execution: bool = False, dataset_row: dict = None, failed_item_ids: list = None, mobile_parallel_mode: str = 'distribute', mobile_device_ids: list = None):
        definitive_only = FlowService.is_definitive_only_schedule(db, schedule_id)
        flow_meta = None
        # 1. Try loading by FlowDB.id directly if numeric
        try:
            numeric_id = int(flow_id)
            flow_meta = FlowService.load(db, flow_id=numeric_id, company_id=company_id, definitive_only=definitive_only)
        except (ValueError, TypeError):
            pass

        # 2. If no nodes found, try loading by project_id (feature_id) with flow_type
        if not flow_meta or not flow_meta.get('nodes'):
            try:
                numeric_proj_id = int(flow_id)
                flow_meta = FlowService.load(db, project_id=numeric_proj_id, company_id=company_id, flow_type=flow_type, definitive_only=definitive_only)
            except (ValueError, TypeError):
                pass

        if not flow_meta or not flow_meta.get('nodes'):
            logger.warning(f"Flow {flow_id} (flow_type={flow_type}) not found or has no nodes for company {company_id}")
            return 0, 1

        feature_name = "Unknown Feature"
        product_id = flow_meta.get('product_id')
        if flow_meta.get('project_id'):
            feature = db.query(FeatureModel).filter(FeatureModel.id == flow_meta.get('project_id')).first()
            if feature:
                feature_name = feature.name
                if not product_id: product_id = feature.product_id

        if not product_id:
            product_id = 0

        if not env_id and product_id:
            from app.services.environment_service import EnvironmentService
            envs = EnvironmentService.get_by_project(db, product_id)
            if envs:
                env_id = envs[0].id

        variables = FlowExecutorService.get_merged_variables(db, product_id, env_id)

        if flow_type == 'mobile' and mobile_parallel_mode == 'replicate':
            target_devices = FlowExecutorService._resolve_mobile_device_targets(
                db, product_id, max_concurrency=max_concurrency,
                mobile_parallel_mode=mobile_parallel_mode, mobile_device_ids=mobile_device_ids
            )
            max_workers = max(1, len(target_devices))
            if max_workers > 1:
                logger.info(f"📱 [MOBILE REPLICATE] Running flow {flow_id} on {max_workers} device(s): {target_devices}")
                shared_replicate_batch_id = f"sched_{uuid.uuid4().hex}"
                success_count = 0
                fail_count = 0
                def process_mobile_replicate_run(idx):
                    thread_db = SessionLocal()
                    try:
                        return FlowExecutorService.execute_flow_logic(
                            thread_db, flow_meta, product_id, env_id, company_id,
                            copy.deepcopy(variables), feature_name=feature_name, schedule_id=schedule_id,
                            user_id=user_id, capture_video=capture_video, capture_screenshot=capture_screenshot,
                            flow_type=flow_type, visible_execution=visible_execution, dataset_row=dataset_row,
                            failed_item_ids=failed_item_ids, device_id=target_devices[idx],
                            mobile_parallel_mode=mobile_parallel_mode, mobile_device_ids=mobile_device_ids,
                            max_concurrency=max_concurrency,
                            _base_batch_id=f"{shared_replicate_batch_id}_path_dev{idx+1}"
                        )
                    except Exception as e:
                        logger.error(f"Mobile replicate flow run {idx+1} failed: {e}")
                        return 0, 1
                    finally:
                        thread_db.close()

                with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
                    results = list(executor.map(process_mobile_replicate_run, range(max_workers)))
                for s, f in results:
                    success_count += s
                    fail_count += f
                return success_count, fail_count
            return FlowExecutorService.execute_flow_logic(
                db, flow_meta, product_id, env_id, company_id, variables,
                feature_name=feature_name, schedule_id=schedule_id, user_id=user_id,
                capture_video=capture_video, capture_screenshot=capture_screenshot,
                flow_type=flow_type, visible_execution=visible_execution, dataset_row=dataset_row,
                failed_item_ids=failed_item_ids,
                device_id=target_devices[0] if target_devices else None,
                mobile_parallel_mode=mobile_parallel_mode, mobile_device_ids=mobile_device_ids,
                max_concurrency=max_concurrency
            )
        elif flow_type == 'mobile':
            return FlowExecutorService.execute_flow_logic(
                db, flow_meta, product_id, env_id, company_id, variables,
                feature_name=feature_name, schedule_id=schedule_id, user_id=user_id,
                capture_video=capture_video, capture_screenshot=capture_screenshot,
                flow_type=flow_type, visible_execution=visible_execution, dataset_row=dataset_row,
                failed_item_ids=failed_item_ids,
                mobile_parallel_mode=mobile_parallel_mode, mobile_device_ids=mobile_device_ids,
                max_concurrency=max_concurrency
            )

        max_workers = max_concurrency if max_concurrency else 1
        if max_workers > 1:
            success_count = 0
            fail_count = 0
            def process_flow_run(idx):
                f_s, f_f = 0, 0
                thread_db = SessionLocal()
                try:
                    s, f = FlowExecutorService.execute_flow_logic(
                        thread_db, flow_meta, product_id, env_id, company_id, 
                        copy.deepcopy(variables), feature_name=feature_name, schedule_id=schedule_id, 
                        user_id=user_id, capture_video=capture_video, capture_screenshot=capture_screenshot, 
                        flow_type=flow_type, visible_execution=visible_execution, dataset_row=dataset_row,
                        failed_item_ids=failed_item_ids
                    )
                    f_s = s
                    f_f = f
                except Exception as ex:
                    logger.error(f"Failed execution run {idx+1} for flow {flow_id}: {ex}")
                    f_f = 1
                finally:
                    thread_db.close()
                return f_s, f_f

            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
                full_results = list(executor.map(process_flow_run, range(max_workers)))
            for s, f in full_results:
                success_count += s
                fail_count += f
            return success_count, fail_count
        else:
            return FlowExecutorService.execute_flow_logic(db, flow_meta, product_id, env_id, company_id, variables, feature_name=feature_name, schedule_id=schedule_id, user_id=user_id, capture_video=capture_video, capture_screenshot=capture_screenshot, flow_type=flow_type, visible_execution=visible_execution, dataset_row=dataset_row, failed_item_ids=failed_item_ids)

    @staticmethod
    def execute_suite(db: Session, product_id: int, env_id: int, company_id: int, schedule_id: int = None, user_id: int = 1, max_concurrency: int = None, flow_type: str = 'api', capture_video: bool = False, capture_screenshot: bool = False, visible_execution: bool = False, dataset_row: dict = None, failed_item_ids: list = None, mobile_parallel_mode: str = 'distribute', mobile_device_ids: list = None):
        """
        Executes all features within a product.
        """
        feature_objs = db.query(FeatureModel).filter(FeatureModel.product_id == product_id).all()
        features = [{'id': f.id, 'name': f.name, 'product_id': f.product_id} for f in feature_objs]
        
        if not features:
            logger.warning(f"No features found for product {product_id}")
            return 0, 0

        # Resolve fallback env if none provided
        if not env_id:
            from app.services.environment_service import EnvironmentService
            envs = EnvironmentService.get_by_project(db, product_id)
            if envs:
                fallback_env = envs[0]
                env_id = fallback_env.id
                logger.info(f"    ⚠️ No Environment selected for Suite. Fallback to First Env: {fallback_env.name} (ID: {fallback_env.id})")

        # RAW VARIABLES (Objects converted to safe dicts)
        variables = FlowExecutorService.get_merged_variables(db, product_id, env_id)
        
        total_success = 0
        total_fail = 0

        logger.info(f"🚀 Executing Suite for Product {product_id} - {len(features)} Features")

        # Worker Function for Execution
        def process_feature(feature, target_device_id=None):
            f_success = 0
            f_fail = 0
            thread_db = SessionLocal()
            start_t = time.time()
            try:
                logger.info(f"  📂 Feature '{feature['name']}' (ID: {feature['id']}, device_id={target_device_id}) STARTED at t={start_t:.2f}")
                definitive_only = FlowService.is_definitive_only_schedule(thread_db, schedule_id)
                flows = FlowService.list_by_project(thread_db, feature['id'], company_id, definitive_only=definitive_only)
                
                if flows:
                    latest_flow, resolved_ft = FlowExecutorService._select_executable_flow(flows, flow_type)
                    if not latest_flow or (latest_flow.get('steps_count', 0) == 0):
                        logger.warning(f"No flows with executable steps found for feature {feature['id']}. Skipping.")
                        return f_success, f_fail
                    s, f = FlowExecutorService.execute_flow_logic(
                        thread_db, latest_flow, product_id, env_id, company_id, 
                        copy.deepcopy(variables),
                        feature_name=feature['name'], schedule_id=schedule_id, user_id=user_id,
                        capture_video=capture_video, capture_screenshot=capture_screenshot,
                        flow_type=resolved_ft or flow_type, visible_execution=visible_execution, dataset_row=dataset_row,
                        failed_item_ids=failed_item_ids, device_id=target_device_id,
                        mobile_parallel_mode=mobile_parallel_mode, mobile_device_ids=mobile_device_ids,
                        max_concurrency=max_concurrency
                    )
                    f_success = s
                    f_fail = f
            except Exception as feat_ex:
                logger.error(f"Failed to process feature {feature['id']}: {feat_ex}")
                import traceback; traceback.print_exc()
                f_fail = 1
            finally:
                thread_db.close()
                elapsed = time.time() - start_t
                logger.info(f"  ✅ Feature '{feature['name']}' DONE in {elapsed:.1f}s")
            return f_success, f_fail

        if flow_type == 'mobile' and mobile_parallel_mode == 'replicate':
            target_devices = FlowExecutorService._resolve_mobile_device_targets(
                db, product_id, max_concurrency=max_concurrency,
                mobile_parallel_mode=mobile_parallel_mode, mobile_device_ids=mobile_device_ids
            )
            if not target_devices:
                target_devices = [None]
            logger.info(f"📱 [MOBILE REPLICATE SUITE] Running {len(features)} feature(s) across {len(target_devices)} device(s): {target_devices}")
            def run_features_on_device(dev_id):
                d_s, d_f = 0, 0
                for feat in features:
                    s, f = process_feature(feat, target_device_id=dev_id)
                    d_s += s
                    d_f += f
                return d_s, d_f

            if len(target_devices) > 1:
                with concurrent.futures.ThreadPoolExecutor(max_workers=len(target_devices)) as executor:
                    full_results = list(executor.map(run_features_on_device, target_devices))
            else:
                full_results = [run_features_on_device(target_devices[0])]
        else:
            if flow_type == 'mobile':
                target_devices = FlowExecutorService._resolve_mobile_device_targets(
                    db, product_id, max_concurrency=max_concurrency,
                    mobile_parallel_mode=mobile_parallel_mode, mobile_device_ids=mobile_device_ids
                )
                requested_workers = max_concurrency if (max_concurrency and max_concurrency > 0) else len(target_devices)
                max_workers = max(1, min(len(features) or 1, requested_workers or 1, len(target_devices) or 1))
            else:
                max_workers = max_concurrency if max_concurrency else settings.MAX_CONCURRENT_FEATURES
            
            logger.info(f"🚀 Starting suite execution with {max_workers} worker(s)")
            
            if max_workers > 1:
                with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
                    full_results = list(executor.map(process_feature, features))
            else:
                full_results = [process_feature(f) for f in features]

        # Aggregate Results
        for s, f in full_results:
            total_success += s
            total_fail += f
        
        return total_success, total_fail
