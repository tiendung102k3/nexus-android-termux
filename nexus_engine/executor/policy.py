"""Safety & Policy Guard preventing unapproved destructive or sensitive actions."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class SafetyPolicy:
    allow_app_uninstall: bool = False
    allow_shell_commands: bool = False
    allow_payment_keywords: bool = False
    stop_on_secure_blank: bool = True
    max_retries_per_step: int = 2
    max_steps_per_task: int = 50
    blocked_packages: set[str] = field(default_factory=set)

    def check_action(self, action: str, params: dict[str, object], foreground_pkg: str | None = None) -> tuple[bool, str | None]:
        if foreground_pkg and foreground_pkg in self.blocked_packages:
            return False, f"Blocked package in foreground: {foreground_pkg}"
        if action == "app_uninstall" and not self.allow_app_uninstall:
            return False, "Action 'app_uninstall' blocked by policy (allow_app_uninstall=false)"
        if action == "shell" and not self.allow_shell_commands:
            return False, "Action 'shell' blocked by policy (allow_shell_commands=false)"
        if action == "type_text" and not self.allow_payment_keywords:
            text = str(params.get("text", "")).lower()
            for kw in ("cvv", "pin code", "mã otp"):
                if kw in text:
                    return False, f"Sensitive input keyword '{kw}' requires AI/user confirmation"
        return True, None

    def to_dict(self) -> dict[str, object]:
        return {
            "allow_app_uninstall": self.allow_app_uninstall,
            "allow_shell_commands": self.allow_shell_commands,
            "allow_payment_keywords": self.allow_payment_keywords,
            "stop_on_secure_blank": self.stop_on_secure_blank,
            "max_retries_per_step": self.max_retries_per_step,
            "max_steps_per_task": self.max_steps_per_task,
            "blocked_packages": sorted(self.blocked_packages),
        }
