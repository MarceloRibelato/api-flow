import json
import logging
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

class QueueExecutorService:
    @staticmethod
    def execute_queue_step(
        step: Dict[str, Any],
        variables: Dict[str, Any]
    ) -> Dict[str, Any]:
        """
        Executa um step de mensageria: Publicar (publish) ou Consumir (consume).
        """
        from app.services.variable_resolver import replace_vars, replace_vars_in_data
        from app.services.extraction_engine import process_extractions
        from app.services.assertion_engine import evaluate_all_assertions
        import time

        props = step.get('properties', {}) if isinstance(step.get('properties'), dict) else {}
        merged = {**props, **step}

        broker = merged.get('broker', 'rabbitmq')
        action = merged.get('action', 'publish')
        connection_string_template = merged.get('connectionString') or merged.get('connection_string') or ''
        queue_name_template = merged.get('queueName') or merged.get('queue_name') or ''
        payload_template = merged.get('payload', '')
        timeout = int(merged.get('timeout', 30000) or 30000)
        assertions = merged.get('assertions', []) or []
        extracts = merged.get('extracts', []) or []
        if isinstance(assertions, str):
            try: assertions = json.loads(assertions)
            except Exception: assertions = []
        if isinstance(extracts, str):
            try: extracts = json.loads(extracts)
            except Exception: extracts = []

        # Interpolação
        conn_str = replace_vars(str(connection_string_template or ""), variables)
        queue_name = replace_vars(str(queue_name_template or ""), variables)

        # Tratar Payload (pode ser dict ou string)
        if isinstance(payload_template, (dict, list)):
            payload_str = json.dumps(replace_vars_in_data(payload_template, variables))
        else:
            payload_str = replace_vars(str(payload_template or ""), variables)

        start_time = time.time()
        result = {
            "step_id": step.get('id'),
            "name": step.get('name'),
            "broker": broker,
            "action": action,
            "queue": queue_name,
            "status": 500,
            "error": None,
            "response_time": 0,
            "message": None,
            "extracted": {}
        }

        try:
            if broker == 'rabbitmq':
                res = QueueExecutorService._execute_rabbitmq(action, conn_str, queue_name, payload_str, timeout)
            elif broker == 'sqs':
                res = QueueExecutorService._execute_sqs(action, conn_str, queue_name, payload_str, timeout)
            elif broker == 'service_bus':
                res = QueueExecutorService._execute_service_bus(action, conn_str, queue_name, payload_str, timeout)
            else:
                raise ValueError(f"Broker não suportado: {broker}")

            result.update(res)

            # Assertions / Extracts para Consumer
            if action == 'consume' and result.get('status') == 200:
                msg_raw = result.get('message')
                msg_text = msg_raw if isinstance(msg_raw, str) else json.dumps(msg_raw, ensure_ascii=False)
                msg_dict = None
                try:
                    if isinstance(msg_raw, str):
                        msg_dict = json.loads(msg_raw)
                    elif isinstance(msg_raw, (dict, list)):
                        msg_dict = msg_raw
                except Exception:
                    msg_dict = {"raw": msg_raw}

                extracted = process_extractions(
                    extracts, {}, msg_dict, variables,
                    resp_status=200, resp_text=msg_text
                )
                result['extracted'] = extracted

                resolved_assertions = replace_vars_in_data(assertions, variables) if assertions else []
                assertion_results, assertions_passed = evaluate_all_assertions(
                    resolved_assertions, 200, {}, msg_dict, msg_text,
                    int((time.time() - start_time) * 1000)
                )
                result['assertion_results'] = assertion_results
                result['assertions_passed'] = assertions_passed
            else:
                result['assertions_passed'] = True # Publish sempre passa se não deu erro

        except Exception as e:
            logger.error(f"Erro no QueueExecutor ({broker} - {action}): {e}")
            result['error'] = str(e)
            result['assertions_passed'] = False

        result['response_time'] = int((time.time() - start_time) * 1000)
        return result

    @staticmethod
    def _execute_rabbitmq(action: str, conn_str: str, queue_name: str, payload: str, timeout_ms: int):
        try:
            import pika
        except ImportError:
            return {"status": 500, "error": "Pacote 'pika' não instalado no backend."}
        
        connection = None
        try:
            params = pika.URLParameters(conn_str)
            connection = pika.BlockingConnection(params)
            channel = connection.channel()
            channel.queue_declare(queue=queue_name, durable=True)

            if action == 'publish':
                channel.basic_publish(
                    exchange='',
                    routing_key=queue_name,
                    body=payload,
                    properties=pika.BasicProperties(delivery_mode=2) # Persistent
                )
                return {"status": 200, "message": "Mensagem publicada com sucesso"}
            
            elif action == 'consume':
                # Consumir apenas 1 mensagem
                timeout_sec = timeout_ms / 1000.0
                method_frame, header_frame, body = next(channel.consume(queue=queue_name, inactivity_timeout=timeout_sec))
                if method_frame:
                    channel.basic_ack(method_frame.delivery_tag)
                    return {"status": 200, "message": body.decode('utf-8') if body else None}
                else:
                    return {"status": 404, "error": "Timeout: Nenhuma mensagem encontrada"}
            else:
                return {"status": 400, "error": f"Ação desconhecida: {action}"}
        except Exception as e:
            return {"status": 500, "error": str(e)}
        finally:
            if connection:
                try:
                    if not getattr(connection, 'is_closed', False):
                        connection.close()
                except Exception:
                    pass

    @staticmethod
    def _execute_sqs(action: str, queue_url: str, queue_name: str, payload: str, timeout_ms: int):
        try:
            import boto3
        except ImportError:
            return {"status": 500, "error": "Pacote 'boto3' não instalado no backend."}
        
        # Para AWS SQS, a conn_str costuma ser a URL da Fila ou um json com chaves.
        # Simplificaremos assumindo que as credenciais AWS_ACCESS_KEY_ID estão no ambiente
        # ou passadas de outra forma, e queue_url contém a URL.
        try:
            # Em um ambiente real, deve-se extrair as credenciais
            sqs = boto3.client('sqs')
            
            if action == 'publish':
                response = sqs.send_message(
                    QueueUrl=queue_url,
                    MessageBody=payload
                )
                return {"status": 200, "message": f"Message ID: {response.get('MessageId')}"}
            
            elif action == 'consume':
                response = sqs.receive_message(
                    QueueUrl=queue_url,
                    MaxNumberOfMessages=1,
                    WaitTimeSeconds=min(20, int(timeout_ms/1000)) # SQS Long Polling max is 20s
                )
                messages = response.get('Messages', [])
                if messages:
                    message = messages[0]
                    receipt_handle = message['ReceiptHandle']
                    sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=receipt_handle)
                    return {"status": 200, "message": message['Body']}
                return {"status": 404, "error": "Timeout: Nenhuma mensagem encontrada"}
        except Exception as e:
            return {"status": 500, "error": str(e)}

    @staticmethod
    def _execute_service_bus(action: str, conn_str: str, queue_name: str, payload: str, timeout_ms: int):
        try:
            from azure.servicebus import ServiceBusClient, ServiceBusMessage
        except ImportError:
            return {"status": 500, "error": "Pacote 'azure-servicebus' não instalado no backend."}
        
        try:
            client = ServiceBusClient.from_connection_string(conn_str)
            if action == 'publish':
                with client:
                    sender = client.get_queue_sender(queue_name=queue_name)
                    with sender:
                        message = ServiceBusMessage(payload)
                        sender.send_messages(message)
                return {"status": 200, "message": "Mensagem publicada com sucesso"}
            
            elif action == 'consume':
                with client:
                    receiver = client.get_queue_receiver(queue_name=queue_name, max_wait_time=int(timeout_ms/1000))
                    with receiver:
                        for msg in receiver:
                            body = str(msg)
                            receiver.complete_message(msg)
                            return {"status": 200, "message": body}
                return {"status": 404, "error": "Timeout: Nenhuma mensagem encontrada"}
        except Exception as e:
            return {"status": 500, "error": str(e)}
