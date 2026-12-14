from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from sqlalchemy.orm import Session
from datetime import datetime, timezone, timedelta
import logging

from app.models.schedule_models import ScheduleModel
from app.models.api_test_history_models import ApiExecutionHistory
from app.database import SessionLocal
# Import services to execute logic - avoiding circular imports might be tricky
# ideally we move execution logic to a common place or import inside function

# Optimized Scheduler Configuration
job_defaults = {
    'misfire_grace_time': 60,  # Allow up to 60s delay (crucial for container/Windows stability)
    'coalesce': True,          # Combine missed runs into one
    'max_instances': 3         # Allow 3 instances of the same job simultaneously
}

scheduler = BackgroundScheduler(job_defaults=job_defaults)

logger = logging.getLogger(__name__)

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

def _send_schedule_webhook_notifications(db: Session, schedule, success_count: int, fail_count: int):
    """Sends webhook notifications (Slack, Teams, generic) for scheduled execution."""
    if not schedule:
        return
    try:
        target_urls = schedule.notification_urls

        if not target_urls:
            try:
                from app.models.product_models import ProductModel
                from app.models.feature_models import FeatureModel

                product_id_for_url = None

                if schedule.type == 'suite':
                    product_id_for_url = schedule.target_id
                elif schedule.type == 'feature':
                    feat = db.query(FeatureModel).filter(FeatureModel.id == schedule.target_id).first()
                    if feat:
                        product_id_for_url = feat.product_id
                elif schedule.type == 'flow':
                    from app.models.flow_models import FlowDB
                    flow_obj = db.query(FlowDB).filter(FlowDB.id == schedule.target_id).first()
                    if flow_obj:
                        feat = db.query(FeatureModel).filter(FeatureModel.id == flow_obj.project_id).first()
                        if feat:
                            product_id_for_url = feat.product_id

                if product_id_for_url:
                    prod = db.query(ProductModel).filter(ProductModel.id == product_id_for_url).first()
                    if prod and prod.notification_urls:
                        target_urls = prod.notification_urls
                        logger.info(f"Using Product-level webhook for Schedule {schedule.id}")

            except Exception as e:
                logger.error(f"Error fetching product webhook: {e}")

        if target_urls:
            if hasattr(schedule, 'notifications_enabled') and schedule.notifications_enabled is False:
                logger.info(f"Skipping webhook notification for Schedule {schedule.id} (notifications disabled)")
            else:
                logger.info(f"Target URLs for webhook: {target_urls}")
                try:
                    urls = [u.strip() for u in target_urls.split(',') if u.strip()]
                    exec_time_dt = schedule.last_run if schedule.last_run else datetime.now(timezone.utc)
                    if exec_time_dt.tzinfo is not None:
                        exec_time_dt = exec_time_dt.astimezone(timezone.utc).replace(tzinfo=None)
                    br_time = (exec_time_dt - timedelta(hours=3)).strftime("%d/%m/%Y, %H:%M:%S")

                    payload = {
                        "schedule_id": schedule.id,
                        "schedule_name": schedule.name,
                        "type": schedule.type,
                        "target_id": schedule.target_id,
                        "status": schedule.last_run_status,
                        "execution_time": br_time,
                        "success_count": success_count,
                        "fail_count": fail_count
                    }

                    import time
                    import requests
                    for url in urls:
                        try:
                            final_payload = payload
                            headers = {'Content-Type': 'application/json'}

                            if 'hooks.slack.com' in url:
                                color = "#36a64f" if payload['status'] == 'success' else "#d72b3f"
                                final_payload = {
                                    "text": f"Execution Report: {payload['schedule_name']}",
                                    "attachments": [
                                        {
                                            "color": color,
                                            "fields": [
                                                {"title": "Status", "value": payload['status'].upper(), "short": True},
                                                {"title": "Success", "value": str(payload['success_count']), "short": True},
                                                {"title": "Failed", "value": str(payload['fail_count']), "short": True},
                                                {"title": "Target", "value": f"{payload['type'].title()} #{payload['target_id']}", "short": True}
                                            ],
                                            "footer": "API Flow Scheduler",
                                            "ts": int(time.time())
                                        }
                                    ]
                                }
                            elif 'webhook.office.com' in url or 'outlook.office.com' in url:
                                theme_color = "00FF00" if payload['status'] == 'success' else "FF0000"
                                final_payload = {
                                    "@type": "MessageCard",
                                    "@context": "http://schema.org/extensions",
                                    "themeColor": theme_color,
                                    "summary": f"Execution: {payload['schedule_name']}",
                                    "sections": [{
                                        "activityTitle": f"📢 Execution Completed: {payload['schedule_name']}",
                                        "activitySubtitle": f"Status: {payload['status'].upper()}",
                                        "facts": [
                                            {"name": "Success", "value": str(payload['success_count'])},
                                            {"name": "Failed", "value": str(payload['fail_count'])},
                                            {"name": "Time", "value": payload['execution_time']}
                                        ],
                                        "markdown": True
                                    }]
                                }

                            wh_resp = requests.post(url, json=final_payload, headers=headers, timeout=5)
                            logger.info(f"Webhook response: {wh_resp.status_code}")
                        except Exception as wh_err:
                            logger.error(f"Failed to send webhook to {url}: {wh_err}")

                except Exception as notify_err:
                    logger.error(f"Error processing webhooks: {notify_err}")
    except Exception as notify_outer_err:
        logger.error(f"Outer error in notifications dispatch: {notify_outer_err}")


def execute_job_logic(schedule_id: int, failed_item_ids: list = None):
    """
    Original callback function now executed by Celery worker.
    """
    root_logger = logging.getLogger()
    if not any(getattr(h, 'baseFilename', '').endswith('api.log') for h in root_logger.handlers):
        try:
            import os
            from logging.handlers import RotatingFileHandler
            log_file = "/app/api.log" if os.path.exists("/app") else "api.log"
            fh = RotatingFileHandler(log_file, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
            fh.setFormatter(logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s"))
            root_logger.addHandler(fh)
            root_logger.setLevel(logging.INFO)
        except Exception:
            pass

    logger.info(f"Executing scheduled job logic: {schedule_id}, failed_item_ids={failed_item_ids}")
    try:
        import app.models.mock_models  # noqa: F401
        from sqlalchemy.orm import configure_mappers, relationship
        from app.database import Base
        from app.models.team_models import TeamDB
        if any(getattr(m, '_configure_failed', False) for m in Base.registry.mappers):
            TeamDB.__mapper__.add_property('mocks', relationship('ServiceMockDB', back_populates='team', cascade='all, delete-orphan'))
            for m in Base.registry.mappers:
                m._configure_failed = False
            Base.registry._new_mappers = True
            configure_mappers()
            logger.info("Recovered SQLAlchemy mappers in Celery worker memory")
    except Exception as mapper_err:
        logger.warning(f"Mapper check/recovery warning: {mapper_err}")

    db = SessionLocal()
    
    success_count = 0
    fail_count = 0
    schedule = None
    session = None
    dast_session_active = False
    dast_session_cleared = False
    exec_lock_client = None
    exec_lock_key = f"sched_exec_lock:{schedule_id}" if not failed_item_ids else None
    exec_lock_acquired = False
    if exec_lock_key:
        try:
            import redis as _redis
            from app.config import settings as _settings
            exec_lock_client = _redis.from_url(_settings.REDIS_URL, decode_responses=True)
            exec_lock_acquired = bool(exec_lock_client.set(exec_lock_key, "1", nx=True, ex=3600))
            if not exec_lock_acquired:
                logger.warning(f"Skipping duplicate concurrent execution for schedule {schedule_id} (lock active)")
                db.close()
                return
        except Exception as lock_err:
            logger.debug(f"Schedule execution lock unavailable for {schedule_id} (continuing): {lock_err}")
    try:
        schedule = db.query(ScheduleModel).filter(ScheduleModel.id == schedule_id).first()
        if not schedule:
            logger.error(f"Schedule {schedule_id} not found during execution")
            return

        schedule.last_run = datetime.now(timezone.utc)
        
        br_tz = timezone(timedelta(hours=-3))
        job = scheduler.get_job(str(schedule_id))
        if job and getattr(job, 'next_run_time', None):
             nrt = job.next_run_time
             if nrt.tzinfo is not None:
                 nrt = nrt.astimezone(timezone.utc).replace(tzinfo=None)
             schedule.next_run = nrt
        elif schedule.cron_expression:
             try:
                 trigger = CronTrigger.from_crontab(schedule.cron_expression, timezone=br_tz)
                 next_fire = trigger.get_next_fire_time(None, datetime.now(br_tz))
                 schedule.next_run = next_fire.astimezone(timezone.utc).replace(tzinfo=None) if next_fire else None
             except Exception as cron_err:
                 logger.warning(f"Failed to compute next_run for cron '{schedule.cron_expression}': {cron_err}")
        else:
             # Job is a one-time job
             schedule.next_run = None
             schedule.status = 'running'
             logger.info(f"Marking one-time schedule {schedule_id} as running")
        
        db.commit()

        # Audit log for scheduled execution
        if schedule.company_id and schedule.cron_expression:
            try:
                from app.services.audit_service import AuditService
                AuditService.log_action(
                    db=db,
                    company_id=schedule.company_id,
                    user=None, # System execution
                    action="RUN_SCHEDULED_EXECUTION",
                    resource_type="schedule",
                    resource_id=str(schedule.id),
                    resource_name=schedule.name or f"Agendamento #{schedule.id}",
                    details={
                        "schedule_id": schedule.id,
                        "type": schedule.type,
                        "flow_type": getattr(schedule, 'flow_type', 'api'),
                        "target_id": schedule.target_id,
                        "project_id": schedule.target_id if schedule.type == 'feature' else None,
                        "feature_id": schedule.target_id if schedule.type == 'feature' else None,
                        "automated": True
                    }
                )
            except Exception as audit_err:
                logger.error(f"Failed to log scheduled execution audit: {audit_err}")

        # Import services locally
        from app.services.feature_service import FeatureService
        from app.services.flow_service import FlowService
        from app.services.history_service import HistoryService
        from app.services.variable_service import VariableService
        from app.services.flow_executor_service import FlowExecutorService
        from app.schemas.history_schemas import ExecutionHistoryCreate
        import requests
        import time
        import json

        # OPTIMIZATION: Use Session for connection pooling (Keep-Alive)
        # This significantly reduces latency by handling TCP/SSL once.
        session = requests.Session()
        # CRITICAL FIX: Disable proxy detection (can cause 1-2s delay on Windows)
        session.trust_env = False

        # --- EXECUTION LOGIC ---
        try:
            from app.services.dast_service import DastService
            _dast_opts_start = DastService.get_dast_options(schedule_id, db=db, schedule=schedule)
            if _dast_opts_start.get("enabled"):
                DastService.store_dast_options(
                    schedule_id,
                    enabled=True,
                    mode=_dast_opts_start.get("mode", "passive"),
                )
                dast_session_active = True
                dast_session_cleared = DastService.prepare_session(schedule_id)
        except Exception as _dast_prep_err:
            logger.warning(f"🛡️ [DAST] Session prepare warning for schedule {schedule_id}: {_dast_prep_err}")

        mobile_parallel_mode = 'distribute'
        mobile_device_ids = None
        if getattr(schedule, 'flow_type', None) == 'mobile':
            try:
                import redis as _redis
                from app.config import settings as _settings
                _rc = _redis.from_url(_settings.REDIS_URL, decode_responses=True)
                _raw = _rc.get(f'mobile_exec_opts:{schedule.id}')
                if _raw:
                    _opts = json.loads(_raw)
                    mobile_parallel_mode = _opts.get('mobile_parallel_mode') or 'distribute'
                    mobile_device_ids = _opts.get('mobile_device_ids')
            except Exception:
                pass

        if getattr(schedule, 'flow_type', 'api') == 'performance':
            logger.info(f"🚀 Running Scheduled PERFORMANCE Test for {schedule.type} {schedule.target_id}")
            from app.services.performance_service import PerformanceService
            import uuid
            
            job_id = f"perf_{uuid.uuid4().hex}"
            
            definitive_only = FlowService.is_definitive_only_schedule(db, schedule)

            # Helper to extract API list from a flow
            def extract_apis_from_flow(flow_id, proj_id):
                flow_data = FlowService.load(db, proj_id, schedule.company_id, flow_id, definitive_only=definitive_only)
                cards = flow_data.get('cardData', {})
                nodes = flow_data.get('nodes', [])
                
                # Simple extraction, respecting node order might be complex, 
                # but for load testing we often just want the list. 
                # Let's sort by x position roughly.
                nodes.sort(key=lambda n: n.get('position', {}).get('x', 0))
                
                api_list = []
                for n in nodes:
                    c = cards.get(n['id'])
                    if c and c.get('apiCalls'):
                        for api in c['apiCalls']:
                            api_list.append(api)
                return api_list

            final_api_list = []
            
            if schedule.type == 'flow':
                from app.models.flow_models import FlowDB
                f_db = db.query(FlowDB).filter(FlowDB.id == schedule.target_id).first()
                if f_db and getattr(f_db, 'flow_type', 'api') == 'api':
                    final_api_list = extract_apis_from_flow(f_db.id, f_db.project_id)
            elif schedule.type == 'feature':
                # Get the first API flow of the feature to load test
                flows = FlowService.list_by_project(db, schedule.target_id, schedule.company_id, definitive_only=definitive_only)
                api_flows = [f for f in flows if f.get('flow_type') == 'api']
                if api_flows:
                    final_api_list = extract_apis_from_flow(api_flows[0]['id'], schedule.target_id)
            elif schedule.type == 'suite':
                # Extract APIs from all API flows under all features of this product (target_id is product_id)
                from app.models.feature_models import FeatureModel
                features = db.query(FeatureModel).filter(FeatureModel.product_id == schedule.target_id).all()
                for feat in features:
                    flows = FlowService.list_by_project(db, feat.id, schedule.company_id, definitive_only=definitive_only)
                    for flow_obj in flows:
                        if flow_obj.get('flow_type') == 'api':
                            final_api_list.extend(extract_apis_from_flow(flow_obj['id'], feat.id))
            
            if final_api_list:
                from app.models.performance_models import PerformanceTestResult
                
                target_url = final_api_list[0].get("url", "unknown_url") if len(final_api_list) == 1 else "Multiple APIs (Flow)"
                
                # Resolve environment ID fallback if not set
                env_id = schedule.environment_id
                if not env_id:
                    product_id = None
                    if schedule.type == 'suite':
                        product_id = schedule.target_id
                    elif schedule.type == 'feature':
                        from app.models.feature_models import FeatureModel
                        feat = db.query(FeatureModel).filter(FeatureModel.id == schedule.target_id).first()
                        if feat:
                            product_id = feat.product_id
                    elif schedule.type == 'flow':
                        from app.models.flow_models import FlowDB
                        from app.models.feature_models import FeatureModel
                        f_db = db.query(FlowDB).filter(FlowDB.id == schedule.target_id).first()
                        if f_db:
                            feat = db.query(FeatureModel).filter(FeatureModel.id == f_db.project_id).first()
                            if feat:
                                product_id = feat.product_id
                    
                    if product_id:
                        from app.services.environment_service import EnvironmentService
                        envs = EnvironmentService.get_by_project(db, product_id)
                        if envs:
                            env_id = envs[0].id
                            logger.info(f"Resolved fallback environment ID {env_id} for scheduled performance test {schedule.id}")

                # Create result record
                perf_result = PerformanceTestResult(
                    id=job_id,
                    company_id=schedule.company_id,
                    user_id=schedule.user_id or 1,
                    status="pending",
                    virtual_users=schedule.virtual_users or 10,
                    duration_seconds=schedule.duration_seconds or 30,
                    ramp_up_seconds=schedule.ramp_up_seconds or 0,
                    test_name=f"Schedule {schedule.id}: {schedule.name}" if schedule.name else f"Scheduled Perf Test {schedule.id}",
                    target_url=target_url
                )
                db.add(perf_result)
                db.commit()
                
                from app.tasks.execution_tasks import celery_run_load_test
                celery_run_load_test.delay(
                    job_id=job_id,
                    api_list=final_api_list,
                    virtual_users=schedule.virtual_users or 10,
                    duration_seconds=schedule.duration_seconds or 30,
                    ramp_up_seconds=schedule.ramp_up_seconds or 0,
                    company_id=schedule.company_id,
                    user_id=schedule.user_id or 1,
                    test_name=perf_result.test_name,
                    environment_id=env_id,
                    dataset=getattr(schedule, 'dataset', None)
                )
                schedule.last_run_status = 'success' # Indicates it was triggered successfully
                db.commit()
            else:
                logger.error(f"Failed to extract APIs for performance test schedule {schedule.id}")
                schedule.last_run_status = 'failure'
                db.commit()

        elif schedule.type == 'feature':
            feature_id = schedule.target_id
            env_id = schedule.environment_id
            logger.info(f"🚀 Running Scheduled Feature {feature_id} in Env {env_id}")
            dataset = getattr(schedule, 'dataset', None)
            dataset_rows = dataset if isinstance(dataset, list) and len(dataset) > 0 else [None]
            
            s, f = 0, 0
            for row in dataset_rows:
                row_s, row_f = FlowExecutorService.execute_feature_group(
                    db, feature_id, env_id, schedule.company_id, 
                    schedule_id=schedule.id, user_id=schedule.user_id or 1,
                    max_concurrency=getattr(schedule, 'max_concurrency', None),
                    flow_type=getattr(schedule, 'flow_type', 'api'),
                    capture_video=getattr(schedule, 'capture_video', False),
                    capture_screenshot=getattr(schedule, 'capture_screenshot', False),
                    visible_execution=getattr(schedule, 'visible_execution', False),
                    dataset_row=row,
                    failed_item_ids=failed_item_ids,
                    mobile_parallel_mode=mobile_parallel_mode,
                    mobile_device_ids=mobile_device_ids
                )
                s += row_s
                f += row_f
                
            success_count = s
            fail_count = f

            # Determine overall status
            schedule.last_run_status = 'failure' if fail_count > 0 else 'success'
            db.commit()

        elif schedule.type == 'flow':
            flow_id = schedule.target_id
            env_id = schedule.environment_id
            logger.info(f"🚀 Running Scheduled Flow {flow_id} in Env {env_id}")
            dataset = getattr(schedule, 'dataset', None)
            dataset_rows = dataset if isinstance(dataset, list) and len(dataset) > 0 else [None]
            
            s, f = 0, 0
            for row in dataset_rows:
                row_s, row_f = FlowExecutorService.execute_flow_by_id(
                    db, flow_id, env_id, schedule.company_id, 
                    schedule_id=schedule.id, user_id=schedule.user_id or 1,
                    max_concurrency=getattr(schedule, 'max_concurrency', None),
                    flow_type=getattr(schedule, 'flow_type', 'api'),
                    capture_video=getattr(schedule, 'capture_video', False),
                    capture_screenshot=getattr(schedule, 'capture_screenshot', False),
                    visible_execution=getattr(schedule, 'visible_execution', False),
                    dataset_row=row,
                    failed_item_ids=failed_item_ids,
                    mobile_parallel_mode=mobile_parallel_mode,
                    mobile_device_ids=mobile_device_ids
                )
                s += row_s
                f += row_f
                
            success_count = s
            fail_count = f

            # Determine overall status
            schedule.last_run_status = 'failure' if fail_count > 0 else 'success'
            db.commit()

        elif schedule.type == 'suite':
            product_id = schedule.target_id
            env_id = schedule.environment_id
            logger.info(f"🚀 Running Scheduled Suite (Product) {product_id} in Env {env_id}")
            
            # Extract concurrency from schedule (if any)
            concurrency = getattr(schedule, 'max_concurrency', None)
            
            dataset = getattr(schedule, 'dataset', None)
            dataset_rows = dataset if isinstance(dataset, list) and len(dataset) > 0 else [None]
            
            s, f = 0, 0
            for row in dataset_rows:
                row_s, row_f = FlowExecutorService.execute_suite(
                    db, product_id, env_id, schedule.company_id, 
                    schedule_id=schedule.id, user_id=schedule.user_id or 1,
                    max_concurrency=schedule.max_concurrency,
                    flow_type=getattr(schedule, 'flow_type', 'api'),
                    capture_video=getattr(schedule, 'capture_video', False),
                    capture_screenshot=getattr(schedule, 'capture_screenshot', False),
                    visible_execution=getattr(schedule, 'visible_execution', False),
                    dataset_row=row,
                    failed_item_ids=failed_item_ids,
                    mobile_parallel_mode=mobile_parallel_mode,
                    mobile_device_ids=mobile_device_ids
                )
                s += row_s
                f += row_f
                
            success_count = s
            fail_count = f

            # Check if execution was cancelled by user
            was_cancelled = False
            try:
                import redis as _redis
                from app.config import settings as _settings
                _rc = _redis.from_url(_settings.REDIS_URL, decode_responses=True)
                if _rc.get(f'exec_cancel:{schedule_id}'):
                    was_cancelled = True
            except Exception:
                pass
            
            # Update Schedule Status
            if was_cancelled:
                schedule.last_run_status = 'cancelled'
            else:
                schedule.last_run_status = 'failure' if fail_count > 0 else 'success'
            db.commit()

        # Clear live active node highlights before DAST post-scan phase
        try:
            FlowExecutorService._clear_active_nodes(schedule_id)
        except Exception:
            pass

        # Finalize OWASP ZAP DAST scan if enabled for this schedule (unless cancelled)
        try:
            from app.services.dast_service import DastService
            dast_opts = DastService.get_dast_options(schedule_id, db=db, schedule=schedule)
            if dast_opts.get("enabled") and schedule.last_run_status != 'cancelled':
                targets = DastService.get_target_origins(schedule_id)
                if not targets and getattr(schedule, 'environment', None) and getattr(schedule.environment, 'base_url', None):
                    targets = [schedule.environment.base_url]
                DastService.finalize_scan(
                    db=db,
                    schedule=schedule,
                    mode=dast_opts.get("mode", "passive"),
                    target_urls=targets,
                    user_id=schedule.user_id or 1,
                    session_cleared=dast_session_cleared,
                )
        except Exception as dast_err:
            logger.error(f"🛡️ [DAST] Error finalizing DAST scan for schedule {schedule_id}: {dast_err}")

        # Mark one-time schedule as actually completed (or cancelled)
        if not schedule.cron_expression:
            is_cancelled_flag = False
            try:
                import redis as _redis
                from app.config import settings as _settings
                _rc = _redis.from_url(_settings.REDIS_URL, decode_responses=True)
                is_cancelled_flag = bool(_rc.get(f'exec_cancel:{schedule_id}'))
            except Exception:
                pass
            schedule.status = 'cancelled' if (is_cancelled_flag or schedule.last_run_status == 'cancelled') else 'completed'
            db.commit()

    except Exception as e:
        logger.error(f"Error executing job logic {schedule_id}: {e}")
        import traceback
        traceback.print_exc()
        if schedule:
            try:
                schedule.last_run_status = 'failure'
                # Essential: Mark one-time schedule as failed so frontend stops polling
                if not getattr(schedule, 'cron_expression', None):
                    schedule.status = 'failure'
                db.commit()
            except Exception as db_err:
                logger.error(f"Failed to set failure status in DB: {db_err}")
                db.rollback()
        elif schedule_id:
            try:
                from sqlalchemy import text
                db.rollback()
                db.execute(
                    text("UPDATE schedules SET last_run_status = 'failure', status = CASE WHEN cron_expression IS NULL THEN 'failure' ELSE status END WHERE id = :sid"),
                    {"sid": schedule_id}
                )
                db.commit()
            except Exception as raw_db_err:
                logger.error(f"Failed raw SQL failure status update for schedule {schedule_id}: {raw_db_err}")
                db.rollback()

    finally:
        if exec_lock_acquired and exec_lock_client and exec_lock_key:
            try:
                exec_lock_client.delete(exec_lock_key)
            except Exception:
                pass

        if dast_session_active:
            try:
                from app.services.dast_service import DastService
                DastService.release_session(schedule_id)
            except Exception:
                pass

        try:
            from app.services.flow_executor_service import FlowExecutorService
            FlowExecutorService._clear_active_nodes(schedule_id)
        except Exception:
            pass

        # Close the session to free resources
        if session:
            try:
                session.close()
            except Exception:
                pass

        if schedule:
            try:
                _send_schedule_webhook_notifications(db, schedule, success_count, fail_count)
            except Exception as notify_e:
                logger.error(f"Error in scheduler webhook notifications: {notify_e}")

        db.close()

def execute_job(schedule_id: int):
    """
    Callback function executed by the scheduler. Pushes the actual work to Celery.
    """
    logger.info(f"APScheduler pushing job {schedule_id} to Celery")
    from app.tasks.execution_tasks import celery_execute_job
    celery_execute_job.delay(schedule_id)

class SchedulerService:
    def __init__(self):
        self.scheduler = scheduler

    def start(self):
        if not scheduler.running:
            scheduler.start()
            logger.info("APScheduler started")
            
            # Register Maintenance Jobs
            self.add_maintenance_jobs()

    def add_maintenance_jobs(self):
        """
        Registers non-user scheduled maintenance tasks.
        """
        # 1. History Cleanup (Daily at 03:00 AM)
        if not scheduler.get_job('maintenance_purge_history'):
            scheduler.add_job(
                purge_history_job,
                trigger=CronTrigger(hour=3, minute=0),
                id='maintenance_purge_history',
                replace_existing=True
            )
            logger.info("Registered daily history purge job (03:00 AM)")

    def add_job(self, schedule: ScheduleModel, db: Session):
        """
        Adds a job to the scheduler based on the ScheduleModel.
        """
        job_id = str(schedule.id)

        # Remove existing if any (to update)
        if scheduler.get_job(job_id):
            scheduler.remove_job(job_id)

        if schedule.status != 'active':
            return

        br_tz = timezone(timedelta(hours=-3))
        trigger = None
        if schedule.cron_expression:
            trigger = CronTrigger.from_crontab(schedule.cron_expression, timezone=br_tz)
        elif schedule.run_at:
            run_dt = schedule.run_at
            if run_dt.tzinfo is None:
                run_dt = run_dt.replace(tzinfo=timezone.utc)
            trigger = DateTrigger(run_date=run_dt, timezone=timezone.utc)

        if trigger:
            scheduler.add_job(
                execute_job,
                trigger=trigger,
                args=[schedule.id],
                id=job_id,
                replace_existing=True,
                misfire_grace_time=60
            )

            # Update next_run immediately (stored as naive UTC in DB)
            job = scheduler.get_job(job_id)
            next_time = getattr(job, "next_run_time", None) if job else None
            if not next_time and trigger:
                next_time = trigger.get_next_fire_time(None, datetime.now(timezone.utc))
            if next_time:
                if next_time.tzinfo is not None:
                    next_time = next_time.astimezone(timezone.utc).replace(tzinfo=None)
                schedule.next_run = next_time
                db.commit()

    def remove_job(self, schedule_id: int):
        job_id = str(schedule_id)
        if scheduler.get_job(job_id):
            scheduler.remove_job(job_id)

    def sync_jobs(self, db: Session):
        """
        Syncs in-memory scheduler with database schedules (e.g. on startup)
        """
        schedules = db.query(ScheduleModel).filter(
            ScheduleModel.status == 'active',
            ScheduleModel.is_manual == False
        ).all()
        for s in schedules:
            self.add_job(s, db)


def purge_history_job():
    """
    Unified Data Retention maintenance task:
    1. Permanently delete execution records older than retention_days (default 360 days)
    2. Permanently delete performance test results older than retention_days
    3. Cleanup video recordings older than retention_days
    4. Trigger pg_partman maintenance on PostgreSQL if available
    """
    from app.services.history_service import HistoryService
    from app.config import settings
    from app.database import SessionLocal
    from app.models.company_models import CompanyDB
    from app.models.api_test_history_models import (
        ApiExecutionHistory,
        WebExecutionHistory,
        MobileExecutionHistory
    )
    from app.models.performance_models import PerformanceTestResult
    from app.models.user_models import UserDB
    from sqlalchemy import text
    import os
    import shutil
    
    db = SessionLocal()
    try:
        companies = db.query(CompanyDB).all()
        BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        VIDEO_ROOT = os.path.join(BASE_DIR, "data", "videos")
        
        default_days = getattr(settings, "DEFAULT_RETENTION_DAYS", 360)
        
        for company in companies:
            retain_days = company.retention_days or company.history_retention_days or default_days
            threshold = datetime.now(timezone.utc) - timedelta(days=retain_days)
            
            logger.info(f"🏢 Company {company.id}: Data Retention Cleanup (Threshold: {retain_days} days)")
            
            # Find unique batch IDs that will be purged for this company across Web/Mobile/Api
            for ModelClass in (WebExecutionHistory, MobileExecutionHistory, ApiExecutionHistory):
                expired_batches = db.query(ModelClass.batch_id).join(UserDB, ModelClass.user_id == UserDB.id).filter(
                    ModelClass.created_at < threshold,
                    UserDB.company_id == company.id
                ).distinct().all()
                
                for (batch_id,) in expired_batches:
                    if batch_id:
                        batch_path = os.path.join(VIDEO_ROOT, batch_id)
                        if os.path.exists(batch_path):
                            logger.info(f"🧹 Deleting expired recording: {batch_path}")
                            shutil.rmtree(batch_path, ignore_errors=True)
            
            # Permanent delete executions
            deleted_count = HistoryService.permanent_delete_old_records(db, retain_days, company.id)
            logger.info(f"✅ Company {company.id}: Permanently deleted {deleted_count} execution records.")
            
            # Permanent delete performance test results
            perf_deleted = db.query(PerformanceTestResult).filter(
                PerformanceTestResult.company_id == company.id,
                PerformanceTestResult.started_at < threshold
            ).delete(synchronize_session=False)
            db.commit()
            if perf_deleted:
                logger.info(f"📊 Company {company.id}: Deleted {perf_deleted} performance results.")
                
        # Trigger pg_partman maintenance on PostgreSQL if extension exists and ensure DEFAULT partitions
        try:
            if db.bind and "postgresql" in str(db.bind.dialect.name):
                from app.database import ensure_history_partitions
                ensure_history_partitions(db.bind)
                db.execute(text("SELECT partman.run_maintenance();"))
                db.commit()
                logger.info("🔧 pg_partman run_maintenance executed.")
        except Exception as pe:
            logger.debug(f"pg_partman maintenance note: {pe}")
            
    except Exception as e:
        logger.error(f"❌ Failed to run history maintenance: {e}")
    finally:
        db.close()

scheduler_service = SchedulerService()
