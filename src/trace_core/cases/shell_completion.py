from typing import Any

from trace_core.cases.dto import CaseFilterDto
from trace_core.cases.shell_shared import CASE_ACTIONS, CASE_FLAGS, FORMAT_CHOICES, RESUME_LABEL, STATUS_CHOICES
from trace_core.core.cli.registry import ShellContext
from trace_core.core.cli.shell_base import BaseShellHandler


class CaseCompletionMixin(BaseShellHandler):
    def get_completions(self, text: str, ctx: ShellContext) -> list[Any]:
        parts = text.split()
        if not self.owns_text(text):
            return []
        if text.startswith("case"):
            return self._complete_case_command(parts, text, ctx)
        return self._complete_aliases(parts, text, ctx)

    def _complete_case_command(self, parts: list[str], text: str, ctx: ShellContext) -> list[Any]:
        if len(parts) == 1 and (text.endswith(" ") or parts[0] == "case"):
            return CASE_ACTIONS
        if len(parts) == 2 and not text.endswith(" "):
            prefix = parts[1].lower()
            return [(a, d) for a, d in CASE_ACTIONS if a.startswith(prefix)]
        if len(parts) >= 2:
            return self._complete_action_args(parts[1].lower(), parts, text, ctx)
        return []

    def _complete_action_args(self, act: str, parts: list[str], text: str, ctx: ShellContext) -> list[Any]:
        if act == "list":
            return self._complete_list_args(parts, text, ctx)
        if act in (
            "show",
            "select",
            "use",
            "edit",
            "review",
            "close",
            "delete",
            "restore",
            "imaging",
            "imaging-reserve",
            "imaging-acquire",
        ):
            return self._complete_case_targets(act, parts, text, ctx)
        return []

    def _complete_flag_value(self, flag: str, ctx: ShellContext) -> list[Any] | None:
        """Completions for a value-taking list flag. None when the flag takes no values."""
        from trace_core.core.cli.completion import complete_search_terms, complete_tags, filter_completions

        if flag in ("--status", "-s"):
            return filter_completions(STATUS_CHOICES, "", limit=8)
        if flag in ("--output", "-o"):
            return filter_completions(FORMAT_CHOICES, "", limit=8)
        try:
            if not ctx.service:
                return []
            if flag in ("--search", "-q"):
                return complete_search_terms(ctx.service)
            if flag == "--tags":
                return complete_tags(ctx.service)
        except Exception as exc:
            import structlog

            structlog.get_logger().debug("case flag completion failed", flag=flag, error=str(exc))
            return []
        return None

    def _complete_list_args(self, parts: list[str], text: str, ctx: ShellContext) -> list[Any]:
        from trace_core.core.cli.completion import filter_completions

        if len(parts) >= 3 and text.endswith(" "):
            values = self._complete_flag_value(parts[-1], ctx)
            if values is not None:
                return values
        curr = parts[-1] if not text.endswith(" ") else ""
        return filter_completions(CASE_FLAGS, curr)

    def _complete_case_targets(self, act: str, parts: list[str], text: str, ctx: ShellContext) -> list[Any]:
        from trace_core.core.cli.completion import filter_completions

        curr = parts[-1] if not text.endswith(" ") else ""
        case_nums = self._get_candidate_case_numbers(ctx)
        if act == "delete":
            case_nums.append(("--purge", "Permanently erase record"))
        if act == "review":
            case_nums.append(("--resume", RESUME_LABEL))
        # keep forensic hashes out — only case numbers + preview, show up to 15 grouped
        return filter_completions(case_nums, curr, limit=15)

    def _complete_aliases(self, parts: list[str], text: str, ctx: ShellContext) -> list[Any]:
        first_word = parts[0].lower() if parts else ""
        if first_word == "list" and (len(parts) == 1 or text.endswith(" ")):
            return [("cases", "List all forensic cases")]
        if first_word == "create" and (len(parts) == 1 or text.endswith(" ")):
            return [("case", "Guided case creation wizard")]
        if first_word in ("show", "select", "use", "edit", "review", "close", "delete", "restore"):
            curr = parts[-1] if not text.endswith(" ") else ""
            res = [("case", "Case action")] + self._get_candidate_case_numbers(ctx)
            if first_word == "delete":
                res.append(("--purge", "Permanently erase record"))
            if first_word == "review":
                res.append(("--resume", RESUME_LABEL))
            return [(r, m) for r, m in res if r.startswith(curr)]
        return []

    def _prepend_active(self, ranked: list[tuple[str, str]], ctx: ShellContext) -> list[tuple[str, str]]:
        """Ensure the active case heads the list with an Active preview."""
        if ctx.active_case and (not ranked or ranked[0][0] != ctx.active_case.number):
            return [(ctx.active_case.number, f"Active: {ctx.active_case.title}")] + ranked
        return ranked

    def _fallback_candidates(self, ctx: ShellContext) -> list[tuple[str, str]]:
        """Direct service read when the cached ranker is unavailable."""
        candidates: list[tuple[str, str]] = []
        if ctx.active_case:
            candidates.append((ctx.active_case.number, f"Active: {ctx.active_case.title}"))
        if ctx.service:
            try:
                cases = ctx.service.list_cases(CaseFilterDto(include_deleted=True))
                for c in cases[:15]:
                    if not any(c.number == cand[0] for cand in candidates):
                        candidates.append((c.number, c.title[:30]))
            except Exception as exc:
                import structlog

                structlog.get_logger().debug("case candidate fallback failed", error=str(exc))
        return candidates

    def _get_candidate_case_numbers(self, ctx: ShellContext) -> list[tuple[str, str]]:
        # reusable, cached, ranked: active → recent/open, preview "2026-CR-0029 · CLOSED · Title"
        from trace_core.core.cli.completion import (  # local to keep shell independent
            complete_from_cases,
        )

        if ctx.service:
            try:
                active = ctx.active_case.number if ctx.active_case else None
                ranked = complete_from_cases(ctx.service, active_number=active, limit=20)
                # complete_from_cases already ranked + cached + preview; just return
                return self._prepend_active(ranked, ctx)[:20]
            except Exception as exc:
                import structlog

                structlog.get_logger().debug("cached case completions failed", error=str(exc))
        return self._fallback_candidates(ctx)
