from datetime import datetime
from sqlalchemy import Column, Integer, String, DateTime, ForeignKey, Text, JSON
from app.database import Base


class DastScanModel(Base):
    __tablename__ = "dast_scans"

    id = Column(Integer, primary_key=True, index=True)
    schedule_id = Column(Integer, ForeignKey("schedules.id", ondelete="CASCADE"), nullable=True, index=True)
    company_id = Column(Integer, ForeignKey("companies.id"), nullable=True, index=True)
    product_id = Column(Integer, nullable=True, index=True)
    feature_id = Column(Integer, nullable=True, index=True)
    environment_id = Column(Integer, nullable=True)
    user_id = Column(Integer, nullable=True)

    mode = Column(String(20), nullable=False, default="passive")  # 'passive' | 'active'
    status = Column(String(30), nullable=False, default="pending", index=True)  # 'pending' | 'running' | 'completed' | 'failed' | 'unavailable'
    target_urls = Column(JSON, nullable=True)

    high_count = Column(Integer, nullable=False, default=0)
    medium_count = Column(Integer, nullable=False, default=0)
    low_count = Column(Integer, nullable=False, default=0)
    info_count = Column(Integer, nullable=False, default=0)
    total_alerts = Column(Integer, nullable=False, default=0)

    alerts = Column(JSON, nullable=True)
    scan_metrics = Column(JSON, nullable=True)
    error_message = Column(Text, nullable=True)

    started_at = Column(DateTime, default=datetime.utcnow)
    completed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
