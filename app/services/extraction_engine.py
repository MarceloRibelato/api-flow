"""
Extraction Engine — Extracts values from API responses into variables.
Extracted from flow_executor_service.py for modularity and testability.
"""
import json
import logging
import re
from typing import Any, Optional

logger = logging.getLogger(__name__)


def normalize_variable_name(raw_name: Any) -> str:
    """Strips surrounding {{ }} template braces, trims whitespace, and uppercases."""
    if raw_name is None:
        return ""
    s = str(raw_name).strip()
    while s.startswith("{{") and s.endswith("}}") and len(s) >= 4:
        s = s[2:-2].strip()
    return s.upper()


def _traverse_path_parts(data: Any, parts: list) -> Optional[Any]:
    curr = data
    for p in parts:
        if isinstance(curr, dict) and p in curr:
            curr = curr[p]
        elif isinstance(curr, list):
            try:
                curr = curr[int(p)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return curr


def resolve_json_path(data: Any, path: str) -> Optional[Any]:
    """Traverses a JSON object or array supporting dot notation, brackets ([0]), and root ($)."""
    if not path:
        return data
    path_str = str(path).strip()
    if path_str == '$':
        return data
    if path_str.startswith('$.'):
        path_str = path_str[2:]
    elif path_str.startswith('$'):
        path_str = path_str[1:]

    path_str = re.sub(r'\[(\d+)\]', r'.\1', path_str)
    path_str = re.sub(r'\[[\'"]([^\'"]+)[\'"]\]', r'.\1', path_str)
    parts = [p for p in path_str.split('.') if p != '']

    exact = _traverse_path_parts(data, parts)
    if exact is not None:
        return exact

    # Defensive fallback: strip leading 'body.' or 'response.' when data doesn't have that key
    if (
        len(parts) > 1
        and isinstance(data, dict)
        and parts[0].lower() in ('body', 'response')
        and parts[0] not in data
    ):
        return _traverse_path_parts(data, parts[1:])

    return None


def _serialize_extracted_value(val: Any) -> str:
    if isinstance(val, (dict, list)):
        return json.dumps(val, ensure_ascii=False)
    return str(val)


def extract_value(
    rule: dict,
    resp_headers: dict,
    resp_json: Any,
    resp_status: Optional[int] = None,
    resp_text: Optional[str] = None,
) -> tuple:
    """
    Extracts a value from the response based on an extraction rule.
    
    Supports aliases for property/variable keys and header/body/status/text/regex sources.
    Returns (variable_name: str, extracted_value: str | None).
    """
    r_source = str(rule.get('source') or 'body').strip().lower()
    raw_prop = rule.get('property')
    if raw_prop in (None, ''):
        raw_prop = rule.get('path') if rule.get('path') not in (None, '') else (rule.get('jsonPath') or rule.get('json_path') or '')
    r_prop = str(raw_prop or '').strip()

    raw_var = rule.get('variable') or rule.get('variable_name') or rule.get('target_variable') or rule.get('var_name') or ''
    r_var = normalize_variable_name(raw_var)

    val = None
    headers_map = resp_headers or {}
    if r_source in ('header', 'headers'):
        h_key = r_prop.lower()
        val = next((v for k, v in headers_map.items() if str(k).lower() == h_key), None)
    elif r_source == 'body':
        if resp_json is not None:
            val = resolve_json_path(resp_json, r_prop)
        elif resp_text is not None and r_prop in ('', '$'):
            val = resp_text
    elif r_source == 'status' and resp_status is not None:
        val = resp_status
    elif r_source == 'text' and resp_text is not None:
        val = resp_text
    elif r_source == 'regex' and resp_text is not None and r_prop:
        match = re.search(r_prop, str(resp_text))
        if match:
            val = match.group(1) if match.groups() else match.group(0)

    if val is not None and r_var:
        return r_var, _serialize_extracted_value(val)
    return r_var, None


def parse_json_list_field(val: Any) -> list:
    if isinstance(val, str):
        try:
            parsed = json.loads(val)
            return parsed if isinstance(parsed, list) else []
        except Exception:
            return []
    return list(val) if isinstance(val, list) else []


def collect_extract_rules(props: Optional[dict] = None, step_data: Optional[dict] = None) -> list:
    """Combines `extracts` and `extractions` rules from step properties and top-level step dict."""
    rules = []
    for source_obj in (props, step_data):
        if not isinstance(source_obj, dict):
            continue
        for key in ("extracts", "extractions"):
            rules.extend(parse_json_list_field(source_obj.get(key)))
    return rules


def persist_extracted_vars(
    extracted: dict,
    db=None,
    product_id: Optional[int] = None,
    env_id: Optional[int] = None,
) -> None:
    """Persists {VAR_NAME: val} into the environment/global variables table safely."""
    if not extracted or db is None or not product_id:
        return
    try:
        from app.services.variable_service import VariableService
        from app.schemas.variable_schemas import VariableCreate

        for raw_name, raw_val in extracted.items():
            var_name = normalize_variable_name(raw_name)
            if not var_name or raw_val is None:
                continue
            try:
                new_var = VariableCreate(
                    name=var_name,
                    value=_serialize_extracted_value(raw_val),
                    project_id=int(product_id),
                    environment_id=env_id,
                    type="extracted",
                )
                VariableService.create(db, new_var)
            except Exception as db_err:
                logger.warning(f"      ⚠️ Could not persist extracted var '{var_name}' to DB: {db_err}")
    except Exception as outer_err:
        logger.warning(f"      ⚠️ Failed persisting extracted vars batch: {outer_err}")


def process_extractions(rules: list, resp_headers: dict, resp_json: Any,
                        variables_dict: dict, lock=None,
                        db=None, product_id: int = None, env_id: int = None,
                        resp_status: Optional[int] = None, resp_text: Optional[str] = None) -> dict:
    """
    Processes a list of extraction rules against a response.
    
    Updates variables_dict in-place (thread-safe if lock provided).
    Optionally persists to DB via VariableService.
    
    Returns dict of newly extracted {var_name: var_value}.
    """
    extracted = {}
    to_persist = {}

    for rule in rules or []:
        if not isinstance(rule, dict):
            continue
        try:
            var_name, var_value = extract_value(
                rule, resp_headers, resp_json, resp_status=resp_status, resp_text=resp_text
            )
            if var_value is not None and var_name:
                if lock:
                    with lock:
                        variables_dict[var_name] = var_value
                else:
                    variables_dict[var_name] = var_value

                extracted[var_name] = var_value
                logger.info(f"      ✅ Extracted [{var_name}] = '{var_value}'")

                if rule.get('save_to_env', True) is not False:
                    to_persist[var_name] = var_value
        except Exception as ee:
            logger.error(f"        ❌ Extraction Error: {ee}")

    if to_persist and db is not None and product_id is not None:
        persist_extracted_vars(to_persist, db=db, product_id=product_id, env_id=env_id)

    return extracted
