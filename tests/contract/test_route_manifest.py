from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from flask import Flask


EXPECTED_API_ROUTES = {
    ("GET", "/api/health"),
    ("POST", "/api/batch"),
    ("POST", "/api/public/sales/v1/<sale_key>/quotes"),
    ("POST", "/api/public/sales/v1/<sale_key>/orders"),
    ("GET", "/api/public/sales/v1/orders/<order_ref>"),
    ("POST", "/api/public/sales/v1/orders/<order_ref>/payment-check"),
    ("POST", "/api/public/sales/v1/orders/<order_ref>/payment"),
    ("GET", "/api/public/sales/v1/payment-notifications"),
    ("GET", "/api/bug_reports"),
    ("POST", "/api/bug_reports"),
    ("GET", "/api/help"),
    ("GET", "/api/help/articles/<articleId>"),
    ("GET", "/api/help/articles/<articleId>/assets/<path:filename>"),
    ("GET", "/api/help/search"),
    ("GET", "/api/help/releases"),
    ("GET", "/api/help/notices"),
    ("POST", "/api/help/notices/acknowledge"),
    ("GET", "/api"),
    ("GET", "/api/dashboard"),
    ("GET", "/api/debug/log"),
    ("GET", "/api/debug/log_errors"),
    ("GET", "/api/debug/log_frontend"),
    ("GET", "/api/debug/log_info"),
    ("GET", "/api/debug/log_len"),
    ("GET", "/api/debug/log_requests"),
    ("GET", "/api/events"),
    ("POST", "/api/events"),
    ("GET", "/api/events/<int:eventId>"),
    ("POST", "/api/events/<int:eventId>"),
    ("DELETE", "/api/events/<int:eventId>"),
    ("POST", "/api/events/<int:eventId>/add_access"),
    ("GET", "/api/events/<int:eventId>/staff"),
    ("POST", "/api/events/<int:eventId>/staff"),
    ("GET", "/api/events/<int:eventId>/ticket_types"),
    ("POST", "/api/events/<int:eventId>/ticket_types"),
    ("GET", "/api/events/<int:eventId>/promo_codes"),
    ("POST", "/api/events/<int:eventId>/promo_codes"),
    ("POST", "/api/events/<int:eventId>/promo_codes/<int:promoId>"),
    ("GET", "/api/events/<int:eventId>/tickets"),
    ("POST", "/api/events/<int:eventId>/tickets/page"),
    ("GET", "/api/events/<int:eventId>/tickets_stats"),
    ("GET", "/api/events_full"),
    ("GET", "/api/fonts"),
    ("POST", "/api/fonts"),
    ("GET", "/api/fonts/<int:fontId>"),
    ("POST", "/api/frontend_error"),
    ("GET", "/api/img/<int:imgId>"),
    ("POST", "/api/img"),
    ("GET", "/api/managers"),
    ("POST", "/api/managers"),
    ("DELETE", "/api/managers/<int:managerId>"),
    ("GET", "/api/scanner_events/<int:eventId>"),
    ("GET", "/api/staff"),
    ("POST", "/api/staff"),
    ("DELETE", "/api/staff/<int:staffId>"),
    ("POST", "/api/staff/<int:staffId>/reset_password"),
    ("POST", "/api/staff/<int:staffId>/access"),
    ("GET", "/api/ticket_types/<int:typeId>"),
    ("GET", "/api/ticket_types/<int:typeId>/preview"),
    ("POST", "/api/ticket_types/<int:typeId>"),
    ("POST", "/api/tickets"),
    ("POST", "/api/tickets/<int:ticketId>"),
    ("GET", "/api/tickets/<int:ticketId>/purchase"),
    ("DELETE", "/api/tickets/<int:ticketId>"),
    ("POST", "/api/check_ticket"),
    ("POST", "/api/issue_merch"),
    ("GET", "/api/events/<int:eventId>/ticket_categories"),
    ("POST", "/api/auth"),
    ("POST", "/api/logout"),
    ("GET", "/api/user"),
    ("POST", "/api/user/change_name"),
    ("POST", "/api/user/change_password"),
    ("GET", "/api/users"),
    ("GET", "/api/v1/user_info_by_ticket"),
}


@pytest.mark.contract
def test_registered_api_surface_matches_manifest(app: Flask):
    actual = {
        (method, rule.rule)
        for rule in app.url_map.iter_rules()
        if rule.rule.startswith("/api")
        for method in rule.methods
        if method not in {"HEAD", "OPTIONS"}
    }

    assert actual == EXPECTED_API_ROUTES


@pytest.mark.contract
def test_batch_preserves_individual_access_checks(logged_in_admin):
    client = logged_in_admin
    reads = [
        "/api/events", "/api/events/1", "/api/events/1/staff", "/api/events/1/tickets_stats",
        "/api/events/1/ticket_types", "/api/staff", "/api/help/notices",
    ]
    unavailable = ["/api/check_ticket", "/api/help", "/api/batch", "/api/public/sales/v1/payment-notifications"]

    def batch(paths):
        response = client.post("/api/batch", json={"requests": paths})
        assert response.status_code == 200
        return response.json["responses"]

    items = batch(reads)
    assert len(items) == len(reads)
    for path, item in zip(reads, items):
        direct = client.get(path)
        assert item == {"status": direct.status_code, "data": direct.json}
    assert [item["status"] for item in batch(unavailable)] == [404] * len(unavailable)
