"""Security audit logging.

Features:
- All authentication attempts
- Command execution
- File access
- Security violations
"""

import json
import re
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Dict, List, Optional

import structlog

# from src.exceptions import SecurityError  # Future use

logger = structlog.get_logger()


@dataclass
class AuditEvent:
    """Security audit event."""

    timestamp: datetime
    user_id: int
    event_type: str
    success: bool
    details: Dict[str, Any]
    ip_address: Optional[str] = None
    session_id: Optional[str] = None
    risk_level: str = "low"  # low, medium, high, critical

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for storage/logging."""
        data = asdict(self)
        data["timestamp"] = self.timestamp.isoformat()
        return data

    def to_json(self) -> str:
        """Convert to JSON string."""
        return json.dumps(self.to_dict(), default=str)


class AuditStorage:
    """Abstract interface for audit event storage."""

    async def store_event(self, event: AuditEvent) -> None:
        """Store audit event."""
        raise NotImplementedError

    async def get_events(
        self,
        user_id: Optional[int] = None,
        event_type: Optional[str] = None,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
        limit: int = 100,
    ) -> List[AuditEvent]:
        """Retrieve audit events with filters."""
        raise NotImplementedError

    def activity_groups(
        self, start_time: datetime, user_id: int | None = None
    ) -> AsyncIterator[tuple[AuditEvent, int]]:
        """Yield the latest event and row count for each group in the window."""
        raise NotImplementedError

    async def get_security_violations(
        self,
        user_id: Optional[int] = None,
        limit: int = 100,
        start_time: Optional[datetime] = None,
    ) -> List[AuditEvent]:
        """Get security violations."""
        raise NotImplementedError


class InMemoryAuditStorage(AuditStorage):
    """In-memory audit storage for development/testing."""

    def __init__(self, max_events: int = 10000):
        self.events: List[AuditEvent] = []
        self.max_events = max_events

    async def store_event(self, event: AuditEvent) -> None:
        """Store event in memory."""
        self.events.append(event)

        # Trim old events if we exceed limit
        if len(self.events) > self.max_events:
            self.events = self.events[-self.max_events :]

        # Log high-risk events immediately
        if event.risk_level in ["high", "critical"]:
            logger.warning(
                "High-risk security event",
                event_type=event.event_type,
                user_id=event.user_id,
                risk_level=event.risk_level,
                details=event.details,
            )

    async def get_events(
        self,
        user_id: Optional[int] = None,
        event_type: Optional[str] = None,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
        limit: int = 100,
    ) -> List[AuditEvent]:
        """Get filtered events."""
        filtered_events = self.events

        # Apply filters
        if user_id is not None:
            filtered_events = [e for e in filtered_events if e.user_id == user_id]

        if event_type is not None:
            filtered_events = [e for e in filtered_events if e.event_type == event_type]

        if start_time is not None:
            filtered_events = [e for e in filtered_events if e.timestamp >= start_time]

        if end_time is not None:
            filtered_events = [e for e in filtered_events if e.timestamp <= end_time]

        # Stable sorting preserves newest insertion first for equal timestamps.
        newest_first = sorted(
            reversed(filtered_events), key=lambda event: event.timestamp, reverse=True
        )
        return newest_first[:limit]

    async def activity_groups(
        self, start_time: datetime, user_id: int | None = None
    ) -> AsyncIterator[tuple[AuditEvent, int]]:
        for event in self.events:
            if event.timestamp >= start_time and (
                user_id is None or event.user_id == user_id
            ):
                yield event, 1

    async def get_security_violations(
        self,
        user_id: Optional[int] = None,
        limit: int = 100,
        start_time: Optional[datetime] = None,
    ) -> List[AuditEvent]:
        """Get security violations, optionally restricted to a time window."""
        return await self.get_events(
            user_id=user_id,
            event_type="security_violation",
            start_time=start_time,
            limit=limit,
        )


class SQLiteAuditStorage(AuditStorage):
    """Durable audit storage backed by the SQLite ``audit_log`` table.

    Persists events through the existing ``AuditLogRepository`` so audit history
    survives restarts (unlike :class:`InMemoryAuditStorage`). ``session_id`` and
    ``risk_level`` round-trip through the columns added by migration 9; the
    high-risk warning behavior of the in-memory store is preserved.
    """

    def __init__(self, storage: Any) -> None:
        self.storage = storage

    async def store_event(self, event: AuditEvent) -> None:
        """Persist an audit event to the audit_log table.

        A storage failure is logged and swallowed: audit logging sits on the
        auth path (see ``auth_middleware``), and a locked/degraded database must
        not turn every inbound message into an unhandled exception. The event is
        still surfaced via structlog so it is not lost silently.
        """
        from ..storage.models import AuditLogModel

        model = AuditLogModel(
            user_id=event.user_id,
            event_type=event.event_type,
            event_data=event.details,
            success=event.success,
            timestamp=event.timestamp,
            ip_address=event.ip_address,
            risk_level=event.risk_level,
            session_id=event.session_id,
        )
        try:
            await self.storage.audit.log_event(model)
        except Exception as e:
            logger.warning(
                "Failed to persist audit event",
                error=str(e),
                event_type=event.event_type,
                user_id=event.user_id,
                success=event.success,
                details=event.details,
            )

        # Log high-risk events immediately (matches InMemoryAuditStorage).
        if event.risk_level in ["high", "critical"]:
            logger.warning(
                "High-risk security event",
                event_type=event.event_type,
                user_id=event.user_id,
                risk_level=event.risk_level,
                details=event.details,
            )

    async def get_events(
        self,
        user_id: Optional[int] = None,
        event_type: Optional[str] = None,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
        limit: int = 100,
    ) -> List[AuditEvent]:
        """Retrieve filtered audit events from the audit_log table."""
        clauses: List[str] = []
        params: List[Any] = []
        if user_id is not None:
            clauses.append("user_id = ?")
            params.append(user_id)
        if event_type is not None:
            clauses.append("event_type = ?")
            params.append(event_type)
        if start_time is not None:
            clauses.append("timestamp >= ?")
            params.append(start_time)
        if end_time is not None:
            clauses.append("timestamp <= ?")
            params.append(end_time)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        query = (
            f"SELECT * FROM audit_log {where} "
            "ORDER BY timestamp DESC, id DESC LIMIT ?"  # noqa: S608 — clauses are static
        )
        params.append(limit)

        async with self.storage.db_manager.get_connection() as conn:
            cursor = await conn.execute(query, tuple(params))
            rows = await cursor.fetchall()

        return [self._row_to_event(row) for row in rows]

    async def activity_groups(
        self, start_time: datetime, user_id: int | None = None
    ) -> AsyncIterator[tuple[AuditEvent, int]]:
        # Group on payload only for events whose details contribute to the
        # dashboard. Command arguments and file paths never leave SQLite.
        query = """
            SELECT user_id, event_type, success, risk_level,
                   CASE WHEN event_type IN (
                       'security_violation', 'auth_attempt', 'auth_rejections_suppressed'
                   ) THEN event_data END AS group_details,
                   MAX(timestamp) AS timestamp, COUNT(*) AS occurrences
            FROM audit_log
            WHERE timestamp >= ? AND (? IS NULL OR user_id = ?)
            GROUP BY user_id, event_type, success, risk_level, group_details
        """
        async with self.storage.db_manager.get_connection() as conn:
            async with conn.execute(query, (start_time, user_id, user_id)) as cursor:
                async for row in cursor:
                    data = dict(row)
                    count = data.pop("occurrences")
                    data["event_data"] = data.pop("group_details")
                    event = self._row_to_event(data)
                    # MAX loses SQLite's TIMESTAMP converter on legacy UTC rows.
                    if event.timestamp.tzinfo is None:
                        event.timestamp = event.timestamp.replace(tzinfo=UTC)
                    yield event, count

    async def get_security_violations(
        self,
        user_id: Optional[int] = None,
        limit: int = 100,
        start_time: Optional[datetime] = None,
    ) -> List[AuditEvent]:
        """Get security violations, optionally restricted to a time window."""
        return await self.get_events(
            user_id=user_id,
            event_type="security_violation",
            start_time=start_time,
            limit=limit,
        )

    @staticmethod
    def _row_to_event(row: Any) -> AuditEvent:
        """Reconstruct an AuditEvent from an audit_log row."""
        from ..storage.models import AuditLogModel

        model = AuditLogModel.from_row(row)
        return AuditEvent(
            timestamp=model.timestamp,
            user_id=model.user_id,
            event_type=model.event_type,
            success=model.success,
            details=model.event_data or {},
            ip_address=model.ip_address,
            session_id=model.session_id,
            risk_level=model.risk_level,
        )


class AuditLogger:
    """Security audit logger."""

    def __init__(self, storage: AuditStorage):
        self.storage = storage
        logger.info("Audit logger initialized")

    async def log_auth_attempt(
        self,
        user_id: int,
        success: bool,
        method: str,
        reason: Optional[str] = None,
        ip_address: Optional[str] = None,
        suppressed_attempts: int = 0,
    ) -> None:
        """Log authentication attempt.

        ``suppressed_attempts`` reports how many further attempts by the same
        user were absorbed by the caller's throttle window since the previous
        recorded row, so one row still conveys the volume of a flood without
        writing a row per message.
        """
        risk_level = "medium" if not success else "low"

        details: Dict[str, Any] = {"method": method, "reason": reason}
        if suppressed_attempts:
            details["suppressed_attempts"] = suppressed_attempts

        event = AuditEvent(
            timestamp=datetime.now(UTC),
            user_id=user_id,
            event_type="auth_attempt",
            success=success,
            details=details,
            ip_address=ip_address,
            risk_level=risk_level,
        )

        await self.storage.store_event(event)

        logger.info(
            "Authentication attempt logged",
            user_id=user_id,
            method=method,
            success=success,
            reason=reason,
            suppressed_attempts=suppressed_attempts,
        )

    async def log_suppressed_rejections(self, user_id: int, count: int) -> None:
        """Flush an expired throttle window without inventing another attempt."""
        await self.storage.store_event(
            AuditEvent(
                timestamp=datetime.now(UTC),
                user_id=user_id,
                event_type="auth_rejections_suppressed",
                success=False,
                details={"suppressed_attempts": count},
                risk_level="medium",
            )
        )

    async def log_session_event(
        self,
        user_id: int,
        action: str,
        success: bool = True,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Log session-related events."""
        event = AuditEvent(
            timestamp=datetime.now(UTC),
            user_id=user_id,
            event_type="session",
            success=success,
            details={"action": action, **(details or {})},
            risk_level="low",
        )

        await self.storage.store_event(event)

    async def log_command(
        self,
        user_id: int,
        command: str,
        args: List[str],
        success: bool,
        working_directory: Optional[str] = None,
        execution_time: Optional[float] = None,
        exit_code: Optional[int] = None,
    ) -> None:
        """Log command execution."""
        # Determine risk level based on command
        risk_level = self._assess_command_risk(command, args)

        event = AuditEvent(
            timestamp=datetime.now(UTC),
            user_id=user_id,
            event_type="command",
            success=success,
            details={
                "command": command,
                "args": args[:10],  # Limit args for storage
                "working_directory": working_directory,
                "execution_time": execution_time,
                "exit_code": exit_code,
            },
            risk_level=risk_level,
        )

        await self.storage.store_event(event)

        logger.info(
            "Command execution logged",
            user_id=user_id,
            command=command,
            success=success,
            risk_level=risk_level,
        )

    async def log_file_access(
        self,
        user_id: int,
        file_path: str,
        action: str,  # read, write, delete, create
        success: bool,
        file_size: Optional[int] = None,
    ) -> None:
        """Log file access."""
        # Assess risk based on file path and action
        risk_level = self._assess_file_access_risk(file_path, action)

        event = AuditEvent(
            timestamp=datetime.now(UTC),
            user_id=user_id,
            event_type="file_access",
            success=success,
            details={"file_path": file_path, "action": action, "file_size": file_size},
            risk_level=risk_level,
        )

        await self.storage.store_event(event)

    async def log_security_violation(
        self,
        user_id: int,
        violation_type: str,
        details: str,
        severity: str = "medium",
        attempted_action: Optional[str] = None,
    ) -> None:
        """Log security violation."""
        # Map severity to risk level
        risk_mapping = {
            "low": "medium",
            "medium": "high",
            "high": "critical",
            "critical": "critical",
        }
        risk_level = risk_mapping.get(severity, "high")

        event = AuditEvent(
            timestamp=datetime.now(UTC),
            user_id=user_id,
            event_type="security_violation",
            success=False,  # Security violations are always failures
            details={
                "violation_type": violation_type,
                "details": details,
                "severity": severity,
                "attempted_action": attempted_action,
            },
            risk_level=risk_level,
        )

        await self.storage.store_event(event)

        logger.warning(
            "Security violation logged",
            user_id=user_id,
            violation_type=violation_type,
            severity=severity,
            details=details,
        )

    async def log_rate_limit_exceeded(
        self,
        user_id: int,
        limit_type: str,  # request, cost
        current_usage: float,
        limit_value: float,
    ) -> None:
        """Log rate limit exceeded."""
        event = AuditEvent(
            timestamp=datetime.now(UTC),
            user_id=user_id,
            event_type="rate_limit_exceeded",
            success=False,
            details={
                "limit_type": limit_type,
                "current_usage": current_usage,
                "limit_value": limit_value,
                "utilization": current_usage / limit_value if limit_value > 0 else 0,
            },
            risk_level="low",
        )

        await self.storage.store_event(event)

    def _assess_command_risk(self, command: str, args: List[str]) -> str:
        """Assess risk level of command execution."""
        high_risk_commands = {
            "rm",
            "del",
            "delete",
            "format",
            "fdisk",
            "dd",
            "chmod",
            "chown",
            "sudo",
            "su",
            "passwd",
            "curl",
            "wget",
            "ssh",
            "scp",
            "rsync",
        }

        medium_risk_commands = {
            "git",
            "npm",
            "pip",
            "docker",
            "kubectl",
            "make",
            "cmake",
            "gcc",
            "python",
            "node",
        }

        # Match on whole tokens, not substrings: "rm" is inside "terraform"
        # and "confirm", "su" inside "sudo" and "assume", "dd" inside "add", so
        # a substring test filed `terraform plan` and `git add` as high risk and
        # skewed the dashboard's risk distribution.
        tokens = {t for t in re.split(r"[^a-z0-9_]+", command.lower()) if t}

        if tokens & high_risk_commands:
            return "high"
        elif tokens & medium_risk_commands:
            return "medium"
        else:
            return "low"

    def _assess_file_access_risk(self, file_path: str, action: str) -> str:
        """Assess risk level of file access.

        The path is matched with forward slashes: the bot runs on Windows, where
        ``C:\\Users\\me\\.ssh\\id_rsa`` never contained ``/.ssh/`` and every
        system path was rated low.
        """
        sensitive_paths = [
            "/etc/",
            "/var/",
            "/usr/",
            "/sys/",
            "/proc/",
            "/windows/",
            "/program files/",
            "/programdata/",
            "/.env",
            "/.ssh/",
            "/.aws/",
            "/secrets/",
        ]

        risky_actions = {"delete", "write"}

        path_lower = file_path.replace("\\", "/").lower()
        name_tokens = set(re.split(r"[^a-z0-9]+", path_lower.rsplit("/", 1)[-1]))
        name_tokens.update(path_lower.split("/")[:-1])
        sensitive = bool(name_tokens & {"config", "password", "key", "token"}) or any(
            marker in path_lower for marker in sensitive_paths
        )

        # High risk: sensitive paths with write/delete
        if action in risky_actions and sensitive:
            return "high"

        # Medium risk: any sensitive path access or risky actions
        if sensitive or action in risky_actions:
            return "medium"

        return "low"

    async def get_user_activity_summary(
        self, user_id: int, hours: int = 24
    ) -> Dict[str, Any]:
        """Get activity summary for user."""
        start_time = datetime.now(UTC) - timedelta(hours=hours)
        types: Counter[str] = Counter()
        risks: Counter[str] = Counter()
        latest = None
        successful = 0
        async for event, count in self.storage.activity_groups(start_time, user_id):
            types[event.event_type] += count
            risks[event.risk_level] += count
            if event.success:
                successful += count
            if latest is None or event.timestamp > latest:
                latest = event.timestamp

        total = types.total()
        return {
            "user_id": user_id,
            "period_hours": hours,
            "total_events": total,
            "event_types": dict(types),
            "risk_levels": dict(risks),
            "success_rate": successful / total if total else 0,
            "security_violations": types["security_violation"],
            "last_activity": latest.isoformat() if latest else None,
        }

    async def get_security_dashboard(self) -> Dict[str, Any]:
        """Get security dashboard data."""
        # Get recent events (last 24 hours)
        start_time = datetime.now(UTC) - timedelta(hours=24)
        users = set()
        risks: Counter[str] = Counter()
        violations: Counter[str] = Counter()
        failures = 0
        async for event, count in self.storage.activity_groups(start_time):
            users.add(event.user_id)
            risks[event.risk_level] += count
            if event.event_type == "security_violation":
                violations[event.details.get("violation_type", "unknown")] += count
            elif not event.success and event.event_type in {
                "auth_attempt",
                "auth_rejections_suppressed",
            }:
                if event.event_type == "auth_attempt":
                    failures += count
                suppressed = event.details.get("suppressed_attempts", 0)
                if isinstance(suppressed, int) and suppressed > 0:
                    failures += count * suppressed

        return {
            "period": "24_hours",
            "total_events": risks.total(),
            "security_violations": violations.total(),
            "active_users": len(users),
            "risk_distribution": dict(risks),
            "top_violation_types": dict(violations),
            "authentication_failures": failures,
        }
