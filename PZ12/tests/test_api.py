"""Verify RoboTaxi's JSON API against its published OpenAPI responses."""

import json
import unittest

from workflow_fixture import DESTINATION, PHONE, PICKUP, PICKUP_POINT, ScenarioTest


REQUEST_CODE = "/api/auth/request-code"
VERIFY_CODE = "/api/auth/verify-code"
ACCOUNT = "/api/me"
DELETION_CODE = "/api/me/deletion-code"
ADDRESS = "/api/map/address"
QUOTE = "/api/orders/quote"
ORDERS = "/api/orders"
ORDER = "/api/orders/{id}"
CANCEL_ORDER = "/api/orders/{id}/cancel"
TICKETS = "/api/tickets"
TICKET = "/api/tickets/{id}"

PUBLIC_OPERATIONS = (("POST", REQUEST_CODE), ("POST", VERIFY_CODE))
PROTECTED_OPERATIONS = (
    ("GET", ACCOUNT), ("GET", ADDRESS), ("GET", ORDER), ("GET", TICKET),
    ("POST", QUOTE), ("POST", ORDERS), ("POST", CANCEL_ORDER), ("POST", TICKETS),
    ("POST", DELETION_CODE), ("DELETE", ACCOUNT),
)
JSON_TYPES = {"integer": int, "object": dict, "string": str}


class ApiContractTests(ScenarioTest):
    def setUp(self):
        super().setUp()
        self.spec = self.assert_api(self.client.api("GET", "/openapi.json"), 200)

    def assert_documented_response(self, method, template, status, body):
        responses = self.spec["paths"][template][method.lower()]["responses"]
        self.assertIn(str(status), responses, f"{method} {template} did not document HTTP {status}")
        response = responses[str(status)]
        if status == 204:
            self.assertNotIn("content", response)
            self.assertIsNone(body)
            return

        ref = response["content"]["application/json"]["schema"]["$ref"]
        self.assertTrue(ref.startswith("#/components/schemas/"))
        schema = self.spec["components"]["schemas"][ref.rsplit("/", 1)[-1]]
        self.assertIsInstance(body, dict)
        self.assertLessEqual(set(schema["required"]), body.keys())
        for field, value in body.items():
            if field not in schema["properties"]:
                continue
            property_schema = schema["properties"][field]
            if value is not None or not property_schema.get("nullable"):
                self.assertIs(type(value), JSON_TYPES[property_schema["type"]], field)

    def call(self, method, path, status, data=None, *, template=None, **kwargs):
        body = self.assert_api(self.client.api(method, path, data, **kwargs), status)
        self.assert_documented_response(method, template or path.split("?", 1)[0], status, body)
        return body

    def sign_in(self):
        delivery = self.call("POST", REQUEST_CODE, 202, {"phone": PHONE})
        self.assertEqual(delivery["phone"], PHONE)
        return self.call("POST", VERIFY_CODE, 200, {"code": self.received_code()})

    def test_swagger_exposes_all_api_operations(self):
        docs = self.assert_page(self.client.request("/docs"), "/docs", 'id="swagger-ui"')
        self.assertIn('src="/static/swagger.js"', docs)
        self.assert_page(self.client.request("/static/swagger.js"), "/static/swagger.js", "url: '/openapi.json'")
        operations = {
            (method.upper(), path)
            for path, methods in self.spec["paths"].items()
            for method in methods
        }
        self.assertEqual(operations, set(PUBLIC_OPERATIONS + PROTECTED_OPERATIONS))
        self.assertEqual(self.spec["security"], [{"passengerSession": []}])
        cookie = self.spec["components"]["securitySchemes"]["passengerSession"]
        self.assertEqual((cookie["type"], cookie["in"], cookie["name"]), ("apiKey", "cookie", "robotaxi_session"))
        for method, path in PUBLIC_OPERATIONS:
            self.assertEqual(self.spec["paths"][path][method.lower()]["security"], [])
        for method, path in PROTECTED_OPERATIONS:
            self.assertNotIn("security", self.spec["paths"][path][method.lower()])
        for method, path, location, name in (
            ("get", ADDRESS, "query", "point"),
            ("delete", ACCOUNT, "header", "X-Confirmation-Code"),
        ):
            parameter, = self.spec["paths"][path][method]["parameters"]
            self.assertEqual((parameter["in"], parameter["name"], parameter["required"]), (location, name, True))

    def test_every_protected_operation_requires_a_session(self):
        for method, template in PROTECTED_OPERATIONS:
            with self.subTest(method=method, template=template):
                self.call(method, template.format(id=1), 401, template=template)

    def test_http_errors_follow_openapi_and_leave_no_ticket(self):
        self.sign_in()
        ticket = {"topic": "car", "message": "Не вижу автомобиль"}
        self.call("POST", TICKETS, 403, ticket, origin="http://example.invalid")
        self.call("POST", TICKETS, 422, {**ticket, "unexpected": True})
        for method, path, payload, content_type, status in (
            ("POST", TICKETS, b"{", "application/json", 400),
            ("POST", TICKETS, b"[]", "application/json", 400),
            ("POST", TICKETS, b"x" * 64_001, "application/json", 413),
            ("POST", TICKETS, b"topic=car", "application/x-www-form-urlencoded", 415),
            ("DELETE", ACCOUNT, b"{", "application/json", 400),
        ):
            with self.subTest(method=method, path=path, status=status, size=len(payload)):
                actual_status, _, body = self.client.request(
                    path, payload, method=method, headers={"Content-Type": content_type}
                )
                self.assertEqual(actual_status, status)
                self.assert_documented_response(method, path, status, json.loads(body))
        self.call("GET", f"{ADDRESS}?point=bad", 422)
        self.call("GET", ORDER.format(id=999), 404, template=ORDER)
        self.call("GET", TICKET.format(id=999), 404, template=TICKET)
        self.assertEqual(self.query("SELECT COUNT(*) FROM tickets"), [(0,)])
        self.call("GET", ACCOUNT, 200)

    def test_account_order_and_support_work_together_over_api(self):
        account = self.sign_in()
        self.assertEqual(self.call("GET", ACCOUNT, 200), account)
        self.assertEqual(self.query("SELECT phone, name FROM accounts WHERE id = ?", account["id"]),
                         [(account["phone"], account["name"])])
        address = self.call("GET", f"{ADDRESS}?point={PICKUP_POINT}", 200)
        self.assertEqual(address["label"], PICKUP)
        quote = self.call("POST", QUOTE, 200, {
            "pickup_point": PICKUP_POINT, "to": DESTINATION, "pickup_minutes": 0, "seats": 1,
        })
        order_data = {"quote_token": quote["token"]}
        order = self.call("POST", ORDERS, 201, order_data)
        order_path = ORDER.format(id=order["id"])
        self.assertEqual(self.call("POST", ORDERS, 200, order_data), order)
        self.assertEqual(self.call("GET", order_path, 200, template=ORDER), order)
        self.assertEqual((order["pickup"], order["destination"], order["price"]),
                         (address["label"], quote["destination"], quote["price"]))
        self.assertEqual(order["passenger_id"], account["id"])

        message = "Не вижу автомобиль у места посадки."
        ticket = self.call("POST", TICKETS, 201, {"topic": "car", "message": message, "order_id": order["id"]})
        self.assertEqual(self.call("GET", TICKET.format(id=ticket["id"]), 200, template=TICKET), ticket)
        self.assertEqual(ticket["order_code"], order["code"])
        self.assertEqual(self.query("SELECT passenger_id, order_id, message FROM tickets WHERE id = ?", ticket["id"]),
                         [(account["id"], order["id"], message)])

        self.call("POST", DELETION_CODE, 409)
        cancelled = self.call("POST", CANCEL_ORDER.format(id=order["id"]), 200, template=CANCEL_ORDER)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(self.call("GET", order_path, 200, template=ORDER), cancelled)
        self.assertEqual(self.query("SELECT status FROM orders WHERE id = ?", order["id"]), [("cancelled",)])
        self.call("POST", DELETION_CODE, 202)
        self.call("DELETE", ACCOUNT, 204, confirmation=self.received_code(deletion=True))
        self.call("GET", ACCOUNT, 401)
        for table in ("accounts", "orders", "tickets"):
            self.assertEqual(self.query(f"SELECT COUNT(*) FROM {table}"), [(0,)], table)


if __name__ == "__main__":
    unittest.main(verbosity=2)
