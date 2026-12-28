from dataclasses import dataclass

from localrag.domain.errors import ServiceError
from localrag.domain.models import AnswerResult
from localrag.runtime.query_evidence import bind_result, request_context, unavailable, validate_budget


@dataclass(frozen=True)
class QueryPolicy:
    role: str
    role_label: str
    role_style: str
    answer_language: str
    custom_role: dict | None
    prompt: str


class QueryService:
    """One role/language/model policy and RAG call for both HTTP presentations.

    The policy provider supplies existing role libraries and operator settings;
    it does not contain a second retrieval or prompting pipeline.
    """

    def __init__(self, policy_provider):
        self.provider = policy_provider

    def policy(self, *, role="analyst", role_style=None, answer_language=None,
               ui_language="en", custom_prompt="", role_label="", strict=False):
        p = self.provider
        if strict and role not in p.ROLE_PRESETS and p.get_server_custom_role(role) is None:
            raise ServiceError("validation_error", "Unknown role.", 422)
        role = p.normalize_role_id(role)
        custom = p.get_server_custom_role(role)
        if strict and role not in p.ROLE_PRESETS and custom is None:
            raise ServiceError("validation_error", "Unknown role.", 422)
        style = p.resolve_role_style_for_request(role_style, custom)
        language = p.resolve_answer_language_for_request(answer_language, ui_language, custom)
        prompt = str((custom or {}).get("prompt") or "").strip() or custom_prompt
        return QueryPolicy(
            role=role,
            role_label=p.trim_role_label(role_label or (custom or {}).get("name", "")),
            role_style=style, answer_language=language, custom_role=custom,
            prompt=p.build_role_prompt(language, role, style, custom_role_prompt=prompt),
        )

    def model(self, requested, available, policy, *, allowed=None, default=None, strict=False):
        p = self.provider
        if allowed is not None:
            if requested and requested not in allowed:
                raise ServiceError("model_forbidden", "Requested model is not allowed.", 403)
            available = [name for name in available if name in allowed]
        if strict and requested and requested not in available:
            raise ServiceError("model_unavailable", "Requested model is not available.", 503, True)
        if not available:
            raise ServiceError("model_unavailable", "No permitted model is available.", 503, True)
        role_default = str((policy.custom_role or {}).get("default_model") or "")
        if not requested and getattr(self.provider, "model_apis", {}).get("answer"):
            # Never silently dispatch an API request to another (possibly billed)
            # model simply because it appeared first in the provider's listing.
            selected = default or p.get_default_model([])
            if role_default and (allowed is None or role_default in allowed):
                selected = role_default
            if selected not in available:
                raise ServiceError("model_unavailable", "Requested model is not available.", 503, True)
            return selected
        if not requested and role_default not in available and default in available:
            return default
        return p.resolve_model_for_request(requested, available, policy.custom_role)

    def run(self, question, model, top_k, policy, request_id, *, include_sources=True, require_structured=False,
            capture_evidence=False, evidence_budget=262144):
        if type(capture_evidence) is not bool:
            raise ServiceError("evidence_unavailable", "Private query evidence is unavailable.", 503)
        context = None
        if capture_evidence:
            validate_budget(evidence_budget)
            capture = getattr(self.provider, "_rag_query_with_evidence", None)
            if not callable(capture):
                raise ServiceError("evidence_unavailable", "Private query evidence is unavailable.", 503)
            prompt = policy.prompt
            context = request_context(request_id=request_id, question=question, requested_top_k=top_k,
                role=policy.role, role_style=policy.role_style, answer_language=policy.answer_language, role_prompt=prompt)
            value = capture(question, model, top_k, role_prompt=prompt, evidence_budget=evidence_budget)
        else:
            value = self.provider.rag_query(question, model, top_k, role_prompt=policy.prompt)
        if isinstance(value, AnswerResult):
            # Check the retrieval before hiding sources. Trimming the list would
            # misrepresent which fragments contributed to the answer.
            if require_structured and len(value.sources) > top_k:
                raise ServiceError("internal_error", "The query failed.", 500)
            result = value.model_copy(update={
                "request_id": request_id, "answer_language": context.answer_language if context else policy.answer_language,
                "role": context.role if context else policy.role, "role_style": context.role_style if context else policy.role_style,
                "sources": value.sources if include_sources else [],
            })
            result._query_evidence = None
            if capture_evidence:
                snapshot = value._query_evidence
                if snapshot is None:
                    snapshot = unavailable("P_CAPTURE_MISSING", budget=evidence_budget)
                result._query_evidence = bind_result(snapshot, context, model=result.model,
                    index_revision=result.index_revision, answer=result.answer)
            return result
        # Existing Web extensions can still implement the historical tuple seam.
        if capture_evidence:
            raise ServiceError("evidence_unavailable", "Private query evidence is unavailable.", 503)
        if require_structured:
            raise ServiceError("internal_error", "A structured query result is required.", 500)
        answer, context = value
        return AnswerResult(request_id=request_id, answer=str(answer), model=model,
                            answer_language=policy.answer_language, role=policy.role,
                            role_style=policy.role_style, sources=[], index_revision=None,
                            duration_ms=0, context_preview=str(context or ""))
