"""POST /api/assistant/ask/   GET /api/assistant/status/   (read-only; no write or command code here)."""
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from telemetry.models import Satellite
from . import anomaly, facts as facts_mod, llm

MAX_QUESTION_CHARS = 300
CONTROL_REPLY = ("This assistant is information-only: it can summarise telemetry, alerts and anomalies, "
                 "but it cannot send commands to or change the state of any satellite.")


class AskView(APIView):
    """Body: {"question": "What happened to the satellite today?"}"""

    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "assistant"

    def post(self, request):
        question = request.data.get("question") if hasattr(request.data, "get") else None
        if not isinstance(question, str) or not question.strip():
            return Response({"question": "a non-empty text is required"}, status=400)
        question = question.strip()
        if len(question) > MAX_QUESTION_CHARS:
            return Response({"question": f"at most {MAX_QUESTION_CHARS} characters"}, status=400)

        query = facts_mod.parse_question(question)
        base = {"question": question, "period": query.label, "window_utc": [facts_mod.iso(query.start), facts_mod.iso(query.end)]}

        if query.control_request:
            return Response({**base, "summary": CONTROL_REPLY, "source": "system", "model": None,
                             "grounded": True, "note": "", "facts": None})
        if query.unknown_sat:
            known = list(Satellite.objects.values_list("sat_id", flat=True))
            msg = (f"I do not know a satellite called {query.unknown_sat}. "
                   f"Known satellites: {', '.join(known) if known else 'none yet'}.")
            return Response({**base, "summary": msg, "source": "system", "model": None,
                             "grounded": True, "note": "", "facts": None})
        if not Satellite.objects.exists():
            return Response({**base, "summary": "No satellites have reported telemetry yet.", "source": "system",
                             "model": None, "grounded": True, "note": "", "facts": None})

        facts = facts_mod.build_facts(query)
        answer = llm.summarize(question, facts)
        return Response({**base, **answer, "facts": facts})


class StatusView(APIView):
    """Lets the dashboard show whether the local AI is up."""

    def get(self, request):
        return Response({
            "llm": llm.ollama_status(),
            "anomaly_detector": "isolation_forest" if anomaly.IsolationForest is not None else "robust_zscore",
        })
