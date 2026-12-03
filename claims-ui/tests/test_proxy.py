import unittest

import httpx
from fastapi.testclient import TestClient

from app.main import app


def make_client(handler):
    """Returns a TestClient whose upstream HTTP calls are answered by `handler`."""
    client = TestClient(app)
    client.__enter__()
    app.state.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return client


class ProxyTests(unittest.TestCase):
    def test_forwards_request_and_idempotency_headers_to_backend(self):
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["url"] = str(request.url)
            seen["headers"] = request.headers
            seen["body"] = request.content
            return httpx.Response(202, json={"claimId": "clm_1"}, headers={"X-Correlation-Id": "corr-1"})

        client = make_client(handler)
        self.addCleanup(client.__exit__, None, None, None)

        response = client.post(
            "/api/ingestion/claims",
            json={"policyId": "p1"},
            headers={"Idempotency-Key": "idem-1", "X-Correlation-Id": "corr-1", "Cookie": "secret"},
        )

        self.assertEqual(202, response.status_code)
        self.assertEqual({"claimId": "clm_1"}, response.json())
        self.assertEqual("corr-1", response.headers["x-correlation-id"])
        self.assertEqual("http://127.0.0.1:8081/api/v1/claims", seen["url"])
        self.assertEqual("idem-1", seen["headers"]["idempotency-key"])
        self.assertNotIn("cookie", seen["headers"])
        self.assertEqual(b'{"policyId":"p1"}', seen["body"])

    def test_passes_backend_error_status_through(self):
        client = make_client(lambda request: httpx.Response(404, json={"message": "Claim not found"}))
        self.addCleanup(client.__exit__, None, None, None)

        response = client.get("/api/orchestrator/claims/missing")

        self.assertEqual(404, response.status_code)
        self.assertEqual("Claim not found", response.json()["message"])

    def test_unknown_service_is_rejected(self):
        client = make_client(lambda request: httpx.Response(200))
        self.addCleanup(client.__exit__, None, None, None)

        self.assertEqual(404, client.get("/api/unknown/claims/1").status_code)

    def test_unreachable_backend_returns_bad_gateway(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused", request=request)

        client = make_client(handler)
        self.addCleanup(client.__exit__, None, None, None)

        response = client.get("/api/policy/policies/p1")

        self.assertEqual(502, response.status_code)
        self.assertIn("unreachable", response.json()["error"])


class StatusTests(unittest.TestCase):
    def test_reports_up_and_down_backends(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.port == 8084:
                raise httpx.ConnectError("refused", request=request)
            return httpx.Response(200, json={"status": "UP"})

        client = make_client(handler)
        self.addCleanup(client.__exit__, None, None, None)

        result = client.get("/api/status").json()

        self.assertEqual("DOWN", result["risk"])
        self.assertEqual("UP", result["ingestion"])
        self.assertEqual("UP", result["valuation"])

    def test_details_report_latency_failure_reason_and_components(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.port == 8084:
                raise httpx.ConnectError("refused", request=request)
            if request.url.port == 8083:
                return httpx.Response(503, json={"status": "DOWN"})
            if request.url.port == 8082:
                return httpx.Response(
                    200,
                    json={"status": "UP", "components": {"mongo": {"status": "UP"}, "rabbit": {"status": "DOWN"}}},
                )
            return httpx.Response(200, json={"status": "UP"})

        client = make_client(handler)
        self.addCleanup(client.__exit__, None, None, None)

        body = client.get("/api/status/details").json()
        services = body["services"]

        self.assertIn("checkedAt", body)
        self.assertEqual("DOWN", services["risk"]["status"])
        self.assertIn("Unreachable", services["risk"]["detail"])
        self.assertEqual("DOWN", services["policy"]["status"])
        self.assertEqual("HTTP 503", services["policy"]["detail"])
        self.assertEqual({"mongo": "UP", "rabbit": "DOWN"}, services["orchestrator"]["components"])
        self.assertEqual("UP", services["valuation"]["status"])
        self.assertIsNone(services["valuation"]["detail"])
        self.assertIsInstance(services["valuation"]["latencyMs"], int)

    def test_serves_console_page(self):
        client = make_client(lambda request: httpx.Response(200))
        self.addCleanup(client.__exit__, None, None, None)

        response = client.get("/")

        self.assertEqual(200, response.status_code)
        self.assertIn("Claims Console", response.text)


if __name__ == "__main__":
    unittest.main()
