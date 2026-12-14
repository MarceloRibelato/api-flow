import traceback
from fastapi import APIRouter, HTTPException, Body, WebSocket, WebSocketDisconnect, Depends, Query, status
from pydantic import BaseModel
from typing import List, Optional, Dict, Any
import logging
import uuid
import json
from jose import jwt, JWTError

from app.database import get_db
from app.auth import get_current_user, authenticate_ws_token
from app.models.user_models import UserDB
from app.services.web_inspector_service import WebInspectorService
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

router = APIRouter()

class SessionStartPayload(BaseModel):
    session_id: Optional[str] = None
    steps: Optional[List[Dict[str, Any]]] = None
    product_id: Optional[int] = None
    environment_id: Optional[int] = None
    variables: Optional[Dict[str, Any]] = None

@router.websocket("/session/ws/{session_id}")
async def websocket_endpoint(websocket: WebSocket, session_id: str, token: Optional[str] = Query(None)):
    # Strictly enforce JWT / API Key authentication for WebSocket handshake
    ws_user_id = authenticate_ws_token(token)
    if ws_user_id is None:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await websocket.accept()
    logger.info(f"🟢 [WebSocket] Client connected to session {session_id}")
    
    import asyncio
    
    frame_queue = asyncio.Queue()
    loop = asyncio.get_running_loop()
    
    await WebInspectorService.register_frame_queue(session_id, frame_queue, loop)
    
    async def frame_sender():
        try:
            while True:
                frame_bytes = await frame_queue.get()
                await websocket.send_bytes(frame_bytes)
        except Exception:
            pass
            
    sender_task = asyncio.create_task(frame_sender())
    
    try:
        while True:
            data = await websocket.receive_json()
            message_id = data.get("messageId")
            action_type = data.get("type")
            payload = data.get("payload", {})
            skip_tree = data.get("skip_tree", False)
            
            try:
                if action_type == "interact":
                    result, image_bytes = await WebInspectorService.interact(session_id, payload, skip_tree=skip_tree)
                    await websocket.send_json({"messageId": message_id, "success": True, "data": result})
                    if result.get("has_binary_image") and image_bytes:
                        await websocket.send_bytes(image_bytes)
                    
                elif action_type == "snapshot":
                    result, image_bytes = await WebInspectorService.get_snapshot(session_id, skip_tree=skip_tree)
                    await websocket.send_json({"messageId": message_id, "success": True, "data": result})
                    if result.get("has_binary_image") and image_bytes:
                        await websocket.send_bytes(image_bytes)
                    
                elif action_type == "resize":
                    width = payload.get("width", 1280)
                    height = payload.get("height", 720)
                    result, image_bytes = await WebInspectorService.resize_session(session_id, width, height)
                    await websocket.send_json({"messageId": message_id, "success": True, "data": result})
                    if result.get("has_binary_image") and image_bytes:
                        await websocket.send_bytes(image_bytes)
                
                elif action_type == "test-selector":
                    selector = payload.get("selector")
                    if not selector:
                        await websocket.send_json({"messageId": message_id, "success": False, "error": "Selector is empty."})
                    else:
                        result = await WebInspectorService.test_selector(session_id, selector)
                        await websocket.send_json({"messageId": message_id, "success": True, "data": result})
                        
                elif action_type == "generate-selectors":
                    text = payload.get("text")
                    lws_id = payload.get("lwsId")
                    if not text and not lws_id:
                        await websocket.send_json({"messageId": message_id, "success": False, "error": "Forneça o text ou lwsId do elemento."})
                    else:
                        result = await WebInspectorService.generate_selectors_for_element(session_id, text, lws_id)
                        await websocket.send_json({"messageId": message_id, "success": True, "data": result})
                
                elif action_type == "ai-autocorrect":
                    failed_step = payload.get("failed_step", {})
                    result = await WebInspectorService.ai_analyze_full_tree_and_correct(session_id, failed_step, user_id=ws_user_id)
                    await websocket.send_json({"messageId": message_id, "success": True, "data": result})
                
                else:
                    await websocket.send_json({"messageId": message_id, "success": False, "error": f"Unknown action type: {action_type}"})
                    
            except Exception as e:
                logger.error(f"🔴 [WebSocket] action {action_type} failed: {e}")
                traceback.print_exc()
                # Send error back so frontend Promise can reject
                await websocket.send_json({"messageId": message_id, "success": False, "error": str(e)})
                
    except WebSocketDisconnect:
        logger.info(f"⚪ [WebSocket] disconnected for session {session_id}")
    except Exception as e:
        logger.error(f"🔴 [WebSocket] connection error for session {session_id}: {e}")
    finally:
        sender_task.cancel()
        try:
            await sender_task
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
        try:
            await WebInspectorService.unregister_frame_queue(session_id)
        except Exception:
            pass

@router.post("/session/start")
async def start_web_session(payload: SessionStartPayload = None, initial_url: str = None, session_id: str = None, product_id: Optional[int] = None, environment_id: Optional[int] = None, db: Session = Depends(get_db), current_user: UserDB = Depends(get_current_user)):
    """Starts a live web session."""
    final_session_id = session_id or (payload.session_id if payload else None) or str(uuid.uuid4())
    try:
        import base64
        steps = payload.steps if payload else None
        resolved_product_id = product_id if product_id is not None else (payload.product_id if payload else None)
        resolved_env_id = environment_id if environment_id is not None else (payload.environment_id if payload else None)
        incoming_vars = payload.variables if payload else None
        snapshot, image_bytes = await WebInspectorService.start_session(
            final_session_id,
            initial_url,
            steps=steps,
            user_id=current_user.id,
            db=db,
            product_id=resolved_product_id,
            environment_id=resolved_env_id,
            variables=incoming_vars,
        )
        if image_bytes:
            snapshot["image_b64"] = base64.b64encode(image_bytes).decode("utf-8")
        return {"session_id": final_session_id, **snapshot}
    except Exception as e:
        logger.error(f"Failed to start web session: {e}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/session/{session_id}/progress")
async def get_web_session_progress(session_id: str, current_user: UserDB = Depends(get_current_user)):
    """Returns the real-time execution progress of step replay for a web session."""
    return WebInspectorService.get_progress(session_id)

@router.delete("/session/{session_id}")
async def stop_web_session(session_id: str, current_user: UserDB = Depends(get_current_user)):
    """Stops the web session."""
    try:
        await WebInspectorService.stop_session(session_id)
        return {"status": "success"}
    except Exception as e:
        logger.error(f"Error stopping web session: {e}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/session/{session_id}/snapshot")
async def get_snapshot(session_id: str, current_user: UserDB = Depends(get_current_user)):
    """Gets current browser snapshot."""
    try:
        snapshot, image_bytes = await WebInspectorService.get_snapshot(session_id)
        if image_bytes:
            import base64
            snapshot["image_b64"] = base64.b64encode(image_bytes).decode("utf-8")
        return snapshot
    except Exception as e:
        logger.error(f"Failed to get web snapshot: {e}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/session/{session_id}/resize")
async def resize_session(session_id: str, payload: dict, current_user: UserDB = Depends(get_current_user)):
    """Resizes the browser viewport."""
    try:
        width = payload.get("width", 1280)
        height = payload.get("height", 720)
        snapshot, image_bytes = await WebInspectorService.resize_session(session_id, width, height)
        if image_bytes:
            import base64
            snapshot["image_b64"] = base64.b64encode(image_bytes).decode("utf-8")
        return snapshot
    except Exception as e:
        logger.error(f"Resize session failed: {e}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/session/{session_id}/interact")
async def interact(session_id: str, action: dict, skip_tree: bool = False, db: Session = Depends(get_db), current_user: UserDB = Depends(get_current_user)):
    """Executes a web interaction."""
    try:
        res, image_bytes = await WebInspectorService.interact(session_id, action, skip_tree=skip_tree, db=db)
        if image_bytes:
            import base64
            res["image_b64"] = base64.b64encode(image_bytes).decode("utf-8")
        return res
    except Exception as e:
        logger.error(f"Web interaction failed: {e}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/session/{session_id}/test-selector")
async def test_selector(session_id: str, payload: dict, current_user: UserDB = Depends(get_current_user)):
    """Tests a custom selector and returns the bounding box."""
    try:
        selector = payload.get("selector")
        if not selector:
            return {"success": False, "error": "Selector is empty."}
        return await WebInspectorService.test_selector(session_id, selector)
    except Exception as e:
        logger.error(f"Test selector failed: {e}")
        traceback.print_exc()
        # Do not raise HTTP Exception so the frontend can display the bad selector syntax elegantly
        return {"success": False, "error": str(e)}

@router.post("/session/{session_id}/generate-selectors")
async def generate_selectors(session_id: str, payload: dict, current_user: UserDB = Depends(get_current_user)):
    """Finds an element by text or lwsId and generates semantic selectors for it."""
    try:
        text = payload.get("text")
        lws_id = payload.get("lwsId")
        
        if not text and not lws_id:
            return {"success": False, "error": "Forneça o text ou lwsId do elemento."}
            
        return await WebInspectorService.generate_selectors_for_element(session_id, text, lws_id)
    except Exception as e:
        logger.error(f"Generate selectors failed: {e}")
        traceback.print_exc()
        return {"success": False, "error": str(e)}

@router.post("/session/{session_id}/ai-autocorrect")
async def ai_autocorrect_step(session_id: str, payload: dict, current_user: UserDB = Depends(get_current_user)):
    """
    Analyzes the full DOM tree for a failed step using AI/smart heuristics and returns the optimal component selector.
    """
    try:
        failed_step = payload.get("failed_step", {})
        result = await WebInspectorService.ai_analyze_full_tree_and_correct(session_id, failed_step, user_id=current_user.id)
        return result
    except Exception as e:
        logger.error(f"AI AutoCorrect endpoint failed: {e}", exc_info=True)
        return {"success": False, "error": str(e)}
