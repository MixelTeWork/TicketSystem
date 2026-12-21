import { afterEach, expect, test, vi } from "vitest";
import { fetchDelete, fetchJsonGet, fetchJsonPost, fetchPost, fetchPostForm } from "./fetch";
import { ApiError } from "../api/dataTypes";

afterEach(() =>
{
	document.cookie = "csrf_access_token=; Max-Age=0; path=/";
	vi.unstubAllGlobals();
});

test("sends JSON and returns the API response", async () =>
{
	const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ id: 7 }), { status: 200 }));
	vi.stubGlobal("fetch", fetchMock);

	await expect(fetchJsonPost<{ id: number }>("/api/tickets", { code: "ABC" })).resolves.toEqual({ id: 7 });
	expect(fetchMock).toHaveBeenCalledWith("/api/tickets", expect.objectContaining({
		method: "POST",
		body: JSON.stringify({ code: "ABC" }),
	}));
});

test("uses the backend message for an API error", async () =>
{
	vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({ msg: "No permission" }), { status: 403 })));
	await expect(fetchJsonGet("/api/events")).rejects.toThrow("No permission");
});

test("retains the stable error code independently of its display message", async () =>
{
	vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({ msg: "Мероприятие неактивно", code: "event_inactive" }), { status: 403 })));
	await expect(fetchJsonGet("/api/scanner_events/7")).rejects.toMatchObject({ status: 403, code: "event_inactive" });
});
test("keeps quota details including zero for an explicit confirmation", async () =>
{
	const details = { typeId: 9, quantity: 0, issuedCount: 1, remaining: 0 };
	vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({ msg: "Лимит", code: "ticket_limit_confirmation_required", details }), { status: 409 })));
	await expect(fetchPost("/api/tickets", {})).rejects.toMatchObject({ status: 409, code: "ticket_limit_confirmation_required", details });
});

test("reports an error when the backend returns non-JSON", async () =>
{
	vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("Failure", { status: 502 })));
	await expect(fetchJsonGet("/api/events")).rejects.toThrow("Ошибка API (502)");
});

test("reads the current CSRF cookie for JSON and multipart writes, but not GET", async () =>
{
	const fetchMock = vi.fn().mockImplementation(() => Promise.resolve(new Response("{}")));
	vi.stubGlobal("fetch", fetchMock);
	document.cookie = "csrf_access_token=first; path=/";
	await fetchJsonGet("/api/events");
	await fetchPost("/api/events", { name: "Event" });
	document.cookie = "csrf_access_token=second; path=/";
	await fetchDelete("/api/events/7");
	const form = new FormData();
	form.set("font", new Blob(["font"]));
	await fetchPostForm("/api/fonts", form);
	expect(fetchMock.mock.calls[0][1].headers).not.toHaveProperty("X-CSRF-TOKEN");
	expect(fetchMock.mock.calls[1][1].headers["X-CSRF-TOKEN"]).toBe("first");
	expect(fetchMock.mock.calls[2][1].headers["X-CSRF-TOKEN"]).toBe("second");
	expect(fetchMock.mock.calls[3][1]).toMatchObject({ headers: { "X-CSRF-TOKEN": "second" }, body: form });
	expect(fetchMock.mock.calls[3][1].headers).not.toHaveProperty("Content-Type");
});

test("multipart errors retain HTTP status even when the response is not JSON", async () =>
{
	vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("Unavailable", { status: 503 })));
	await expect(fetchPostForm("/api/fonts", new FormData())).rejects.toEqual(new ApiError("Ошибка API (503)", 503));
});

test("only opted-in GETs share a CSRF-protected POST and retain their own errors", async () =>
{
	document.cookie = "csrf_access_token=secret; path=/";
	const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ responses: [
		{ status: 200, data: { id: 5 } },
		{ status: 403, data: { msg: "Denied", code: "no_access" } },
	] })));
	vi.stubGlobal("fetch", fetchMock);
	const first = fetchJsonGet("/api/events/5", undefined, { batch: true });
	const second = fetchJsonGet("/api/events/5/staff", undefined, { batch: true });
	await expect(first).resolves.toEqual({ id: 5 });
	await expect(second).rejects.toMatchObject({ status: 403, code: "no_access", message: "Denied" });
	expect(fetchMock).toHaveBeenCalledTimes(1);
	expect(fetchMock).toHaveBeenCalledWith("/api/batch", expect.objectContaining({
		method: "POST",
		headers: expect.objectContaining({ "X-CSRF-TOKEN": "secret" }),
		body: JSON.stringify({ requests: ["/api/events/5", "/api/events/5/staff"] }),
	}));
});

test("cancel before dispatch leaves a normal GET", async () =>
{
	const fetchMock = vi.fn().mockResolvedValue(new Response("42"));
	vi.stubGlobal("fetch", fetchMock);
	const cancel = new AbortController();
	const first = fetchJsonGet("/api/events/1", cancel.signal, { batch: true });
	const second = fetchJsonGet("/api/events/2", undefined, { batch: true });
	cancel.abort();
	await expect(first).rejects.toMatchObject({ name: "AbortError" });
	await expect(second).resolves.toBe(42);
	expect(fetchMock).toHaveBeenCalledWith("/api/events/2", expect.objectContaining({ method: "GET" }));
});

test("cancelling one pending read does not cancel the shared fetch", async () =>
{
	const cancel = new AbortController();
	const fetchMock = vi.fn().mockImplementation(async () =>
	{
		cancel.abort();
		return new Response(JSON.stringify({ responses: [{ status: 200, data: 1 }, { status: 200, data: 2 }] }));
	});
	vi.stubGlobal("fetch", fetchMock);
	const first = fetchJsonGet("/api/events/1", cancel.signal, { batch: true });
	const second = fetchJsonGet("/api/events/2", undefined, { batch: true });
	await expect(first).rejects.toMatchObject({ name: "AbortError" });
	await expect(second).resolves.toBe(2);
	expect(fetchMock.mock.calls[0][1].signal.aborted).toBe(false);
});

test("only the item over the batch size limit is read separately", async () =>
{
	const fetchMock = vi.fn()
		.mockResolvedValueOnce(new Response(JSON.stringify({ responses: [
			{ status: 413, data: { code: "batch_response_too_large" } },
			{ status: 200, data: 2 },
		] })))
		.mockResolvedValueOnce(new Response("1"));
	vi.stubGlobal("fetch", fetchMock);
	const reads = [1, 2].map(n => fetchJsonGet(`/api/events/${n}`, undefined, { batch: true }));
	await expect(Promise.all(reads)).resolves.toEqual([1, 2]);
	expect(fetchMock).toHaveBeenCalledTimes(2);
	expect(fetchMock).toHaveBeenLastCalledWith("/api/events/1", expect.objectContaining({ method: "GET" }));
});

test("an older backend without the batch endpoint can still answer the individual reads", async () =>
{
	const fetchMock = vi.fn()
		.mockResolvedValueOnce(new Response("", { status: 404 }))
		.mockResolvedValueOnce(new Response("1"))
		.mockResolvedValueOnce(new Response("2"));
	vi.stubGlobal("fetch", fetchMock);
	const reads = [1, 2].map(n => fetchJsonGet(`/api/events/${n}`, undefined, { batch: true }));
	await expect(Promise.all(reads)).resolves.toEqual([1, 2]);
	expect(fetchMock).toHaveBeenCalledTimes(3);
});

test("a malformed batch rejects every read without replaying it", async () =>
{
	const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ responses: [] })));
	vi.stubGlobal("fetch", fetchMock);
	const reads = [1, 2].map(n => fetchJsonGet(`/api/events/${n}`, undefined, { batch: true }));
	const results = await Promise.allSettled(reads);
	expect(results.map(result => result.status)).toEqual(["rejected", "rejected"]);
	expect(fetchMock).toHaveBeenCalledTimes(1);
});
