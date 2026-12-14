import json
import re
import shlex
from urllib.parse import urlparse

class ImportService:
    @staticmethod
    def parse_curl(curl_command: str) -> dict:
        """
        Parses a cURL command string into a dictionary representing the API request.
        Handles leading shell comments (# ...), CRLF, backslash line continuations,
        escaped double-quoted JSON payloads, and extended curl data/header/url flags.
        """
        lines = curl_command.replace("\r\n", "\n").split("\n")
        cleaned_lines = [line for line in lines if not line.lstrip().startswith("#")]
        cleaned_command = "\n".join(cleaned_lines).strip()
        # Handle unquoted trailing backslash-newline continuations cleanly before shlex
        cleaned_command = re.sub(r"\\\n", " ", cleaned_command).strip()

        if not cleaned_command.lower().startswith("curl"):
            raise ValueError("Invalid cURL command")

        # Basic parsing using shlex to handle quotes correctly
        try:
            tokens = shlex.split(cleaned_command)
        except Exception:
            # Fallback for simple split if shlex fails (e.g. unclosed quotes)
            tokens = cleaned_command.split()

        method = "GET"
        method_explicit = False
        url = ""
        headers = {}
        data_parts = []
        is_json_flag = False
        value_flags = {
            "-A", "--user-agent", "-e", "--referer", "-o", "--output",
            "-m", "--max-time", "--connect-timeout", "-x", "--proxy",
            "-w", "--write-out", "--cert", "--key", "--cacert", "-F", "--form",
        }

        i = 1  # Skip 'curl'
        while i < len(tokens):
            token = tokens[i]

            if token in ("-X", "--request") and i + 1 < len(tokens):
                method = tokens[i + 1].upper()
                method_explicit = True
                i += 2
            elif token.startswith("--request="):
                method = token.split("=", 1)[1].upper()
                method_explicit = True
                i += 1
            elif token == "--url" and i + 1 < len(tokens):
                url = tokens[i + 1].strip("'\"")
                i += 2
            elif token.startswith("--url="):
                url = token.split("=", 1)[1].strip("'\"")
                i += 1
            elif token in ("-H", "--header") and i + 1 < len(tokens):
                header_parts = tokens[i + 1].split(":", 1)
                if len(header_parts) == 2:
                    headers[header_parts[0].strip()] = header_parts[1].strip()
                i += 2
            elif token.startswith("--header="):
                header_parts = token.split("=", 1)[1].split(":", 1)
                if len(header_parts) == 2:
                    headers[header_parts[0].strip()] = header_parts[1].strip()
                i += 1
            elif token in ("-b", "--cookie") and i + 1 < len(tokens):
                headers["Cookie"] = tokens[i + 1]
                i += 2
            elif token in ("-d", "--data", "--data-raw", "--data-binary", "--data-urlencode", "--data-ascii", "--body", "--json") and i + 1 < len(tokens):
                if token == "--json":
                    is_json_flag = True
                data_parts.append(tokens[i + 1])
                if not method_explicit:
                    method = "POST"
                i += 2
            elif any(token.startswith(f + "=") for f in ("--data", "--data-raw", "--data-binary", "--data-urlencode", "--body", "--json")):
                flag_name, flag_val = token.split("=", 1)
                if flag_name == "--json":
                    is_json_flag = True
                data_parts.append(flag_val)
                if not method_explicit:
                    method = "POST"
                i += 1
            elif token in value_flags and i + 1 < len(tokens):
                i += 2
            elif token.startswith("-"):
                i += 1
            else:
                if not url and ("http" in token or token.startswith("/")):
                    url = token
                i += 1

        if is_json_flag and not any(k.lower() == "content-type" for k in headers):
            headers["Content-Type"] = "application/json"

        url = url.strip("'\"")
        body = None
        if data_parts:
            body = data_parts[0] if len(data_parts) == 1 else "&".join(data_parts)

        return {
            "method": method,
            "url": url,
            "headers": [{"key": k, "value": v} for k, v in headers.items()],
            "body": body,
            "params": [],
        }

    @staticmethod
    def parse_postman(collection_data: dict) -> list:
        """
        Parses a Postman Collection JSON (v2.0 and v2.1) into a list of API request objects.
        Robustly handles errors and various body formats.
        """
        requests = []
        
        def extract_items(items):
            if not isinstance(items, list):
                return

            for item in items:
                try:
                    if "item" in item and isinstance(item["item"], list):
                        # Folder (recursive)
                        extract_items(item["item"])
                    elif "request" in item:
                        # Request
                        req = item["request"]
                        
                        method = req.get("method", "GET")
                        
                        # URL Parsing
                        url_obj = req.get("url", {})
                        url = ""
                        if isinstance(url_obj, str):
                            # v2.0 often uses string for URL
                            url = url_obj
                        elif isinstance(url_obj, dict):
                            url = url_obj.get("raw", "")
                            # Fallback: construct from protocol, host, path if raw is missing
                            if not url and "host" in url_obj:
                                protocol = url_obj.get("protocol", "http")
                                host = ".".join(url_obj["host"]) if isinstance(url_obj["host"], list) else url_obj["host"]
                                path = "/".join(url_obj["path"]) if isinstance(url_obj["path"], list) else url_obj.get("path", "")
                                url = f"{protocol}://{host}/{path}"

                        # Headers
                        headers = []
                        if isinstance(req.get("header"), list):
                            for h in req.get("header", []):
                                headers.append({"key": h.get("key", ""), "value": h.get("value", "")})
                            
                        # Body
                        body = None
                        body_data = req.get("body", {})
                        body_mode = body_data.get("mode")
                        
                        if body_mode == "raw":
                            body = body_data.get("raw", "")
                        elif body_mode == "urlencoded":
                            # Convert urlencoded list to JSON-like object or string?
                            # Flow usually expects JSON body for API inputs if it's structured.
                            # For compatibility, let's try to make it a JSON object of keys/values.
                            urlencoded_data = body_data.get("urlencoded", [])
                            if isinstance(urlencoded_data, list):
                                body_dict = {}
                                for param in urlencoded_data:
                                    if not param.get("disabled"):
                                        body_dict[param.get("key")] = param.get("value")
                                body = json.dumps(body_dict)
                        elif body_mode == "formdata":
                             # Similar approach for formdata if needed
                             form_data = body_data.get("formdata", [])
                             if isinstance(form_data, list):
                                body_dict = {}
                                for param in form_data:
                                    if not param.get("disabled"):
                                        body_dict[param.get("key")] = param.get("value")
                                body = json.dumps(body_dict)

                        requests.append({
                            "name": item.get("name", "New Request"),
                            "description": item.get("request", {}).get("description", ""),
                            "method": method,
                            "url": url,
                            "headers": headers,
                            "body": body,
                            "params": [] # Could extract query params from URL object too
                        })
                except Exception as e:
                    print(f"Error parsing Postman item '{item.get('name', 'unknown')}': {e}")
                    # Continue to next item

        if "item" in collection_data:
            extract_items(collection_data["item"])
        elif "requests" in collection_data:
            # Handle Legacy Postman (v1)
            for req in collection_data["requests"]:
                try:
                    url = req.get("url", "")
                    method = req.get("method", "GET")
                    name = req.get("name", "Imported Request")
                    description = req.get("description", "")
                    
                    # Headers are string "key: value\nkey2: value2"
                    headers = []
                    header_str = req.get("headers", "")
                    if header_str:
                        for line in header_str.split("\n"):
                            if ":" in line:
                                key, value = line.split(":", 1)
                                headers.append({"key": key.strip(), "value": value.strip()})

                    # Body
                    body = None
                    data_mode = req.get("dataMode")
                    if data_mode == "raw":
                        body = req.get("rawModeData", "")
                    elif data_mode == "params":
                        data = req.get("data", [])
                        body_dict = {}
                        for d in data:
                            if d.get("enabled", True): # v1 might use 'enabled' boolean? Default true
                                body_dict[d.get("key")] = d.get("value")
                        body = json.dumps(body_dict)

                    requests.append({
                        "name": name,
                        "description": description,
                        "method": method,
                        "url": url,
                        "headers": headers,
                        "body": body,
                        "params": [] 
                    })
                except Exception as e:
                    print(f"Error parsing Legacy Postman item '{req.get('name', 'unknown')}': {e}")
            
        return requests

import_service = ImportService()
