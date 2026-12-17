import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { afterEach, expect, test, vi } from "vitest";
import { eventFixture, ticketTypeFixture, ticketResponseFixture, statsFixture } from "../test/fixtures";
import { useEvent, useEvents, useScannerEvent, useMutationNewEvent, useMutationUpdateEvent, useMutationDeleteEvent } from "./events";
import { useMutationUpdateTicketType, useMutationUpdateCatalog, useTicketType, useTicketTypes } from "./ticketTypes";
import { useLog, useLogCacheClear } from "./log";
import useTickets, { useMutationNewTicket, useMutationDeleteTicket, useTicketStats } from "./tickets";
import { useMutationDeleteStaff, useStaffEvent } from "./staff";

const clients: QueryClient[] = [];

function setup()
{
	const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
	clients.push(client);
	const wrapper = ({ children }: { children: ReactNode }) => createElement(QueryClientProvider, { client }, children);
	return { client, wrapper };
}

function response(data: unknown, status = 200)
{
	return new Response(JSON.stringify(data), { status });
}

afterEach(() =>
{
	cleanup();
	clients.splice(0).forEach(client => client.clear());
	vi.unstubAllGlobals();
});

test("event lists seed details and refetch updates mounted detail queries", async () =>
{
	const event = eventFixture({ id: 7, name: "Before", date: "2026-10-05" });
	const fetchMock = vi.fn().mockResolvedValueOnce(response([event])).mockResolvedValueOnce(response([{ ...event, name: "After" }]));
	vi.stubGlobal("fetch", fetchMock);
	const { client, wrapper } = setup();
	const list = renderHook(() => useEvents(), { wrapper });
	await waitFor(() => expect(client.getQueryData(["event", "7"])).toMatchObject({ name: "Before", date: event.date }));
	const detail = renderHook(() => useEvent(7), { wrapper });
	expect(detail.result.current.data?.name).toBe("Before");
	expect(fetchMock).toHaveBeenCalledTimes(1);
	await act(async () => { await list.result.current.refetch(); });
	await waitFor(() => expect(detail.result.current.data?.name).toBe("After"));
	expect(fetchMock).toHaveBeenCalledTimes(2);
});

test("a cached event list cannot overwrite newer detail data on remount", async () =>
{
	const { client, wrapper } = setup();
	const event = eventFixture({ id: 7, name: "Old" });
	client.setQueryData(["events"], [event], { updatedAt: 100 });
	client.setQueryData(["event", "7"], { ...event, name: "New" }, { updatedAt: 200 });
	renderHook(() => useEvents(), { wrapper });
	expect(client.getQueryData(["event", "7"])).toMatchObject({ name: "New" });
});

test("scanner event lists refresh the shared event cache after assignments change", async () =>
{
	const { client, wrapper } = setup();
	client.setQueryData(["events"], [eventFixture({ id: 7, name: "Revoked" })]);
	const fetchMock = vi.fn().mockResolvedValue(response([]));
	vi.stubGlobal("fetch", fetchMock);
	const { result } = renderHook(() => useEvents({ staleTime: 0 }), { wrapper });
	await waitFor(() => expect(result.current.data).toEqual([]));
	expect(client.getQueryData(["events"])).toEqual([]);
	expect(fetchMock).toHaveBeenCalledWith("/api/events", expect.objectContaining({ method: "GET" }));
});

test.each(["add", "update", "delete"] as const)("%s of another event preserves newer details when the list is reopened", async action =>
{
	const { client, wrapper } = setup();
	const event = eventFixture({ id: 7, name: "Old", date: "2026-10-01" });
	client.setQueryData(["events"], [event, { ...event, id: 8, active: false, ticketCount: 42 }], { updatedAt: 100 });
	client.setQueryData(["event", "7"], { ...event, name: "New" }, { updatedAt: 200 });
	const changedEvent = eventFixture({ id: action == "add" ? 9 : 8, name: "Changed", date: "2026-10-06", active: action == "add" });
	const fetchMock = vi.fn().mockResolvedValue(response(action == "delete" ? { msg: "ok" } : changedEvent));
	vi.stubGlobal("fetch", fetchMock);
	const { result } = renderHook(() => ({ add: useMutationNewEvent(), update: useMutationUpdateEvent(8), remove: useMutationDeleteEvent(8) }), { wrapper });
	await act(async () =>
	{
		const data = { name: changedEvent.name, date: changedEvent.date };
		if (action == "add") await result.current.add.mutateAsync(data);
		else if (action == "update") await result.current.update.mutateAsync(data);
		else await result.current.remove.mutateAsync();
	});
	renderHook(() => useEvents(), { wrapper });
	expect(client.getQueryData(["event", "7"])).toMatchObject({ name: "New" });
	if (action != "delete")
	{
		expect(client.getQueryData(["event", `${changedEvent.id}`])).toMatchObject({ name: "Changed" });
		expect(client.getQueryData(["events"])).toEqual(expect.arrayContaining([expect.objectContaining({
			id: changedEvent.id, active: action == "add", ticketCount: action == "add" ? 0 : 42,
		})]));
	}
	expect(fetchMock).toHaveBeenCalledTimes(1);
});

test("ticket type lists seed editor details and keep them updated after refetch", async () =>
{
	const type = ticketTypeFixture({ id: 9, name: "Before" });
	const fetchMock = vi.fn().mockResolvedValueOnce(response([type])).mockResolvedValueOnce(response([{ ...type, name: "After" }]));
	vi.stubGlobal("fetch", fetchMock);
	const { client, wrapper } = setup();
	const list = renderHook(() => useTicketTypes(7), { wrapper });
	await waitFor(() => expect(client.getQueryData(["ticket_type", "9"])).toEqual(type));
	const detail = renderHook(() => useTicketType(9), { wrapper });
	expect(detail.result.current.data?.name).toBe("Before");
	expect(fetchMock).toHaveBeenCalledTimes(1);
	await act(async () => { await list.result.current.refetch(); });
	await waitFor(() => expect(detail.result.current.data?.name).toBe("After"));
	expect(fetchMock).toHaveBeenCalledTimes(2);
});

test("editing a ticket type updates its event list without refetching it", async () =>
{
	const { client, wrapper } = setup();
	const type = { ...ticketTypeFixture({ id: 9 }), pattern: { width: 100, height: 100, objects: [] } };
	const other = { ...type, id: 10, name: "Other" };
	const updated = { ...type, imageId: 42 };
	client.setQueryData(["ticket_types", "7"], [type, other]);
	const otherEventType = { ...type, id: 11, name: "Another event" };
	client.setQueryData(["ticket_types", "9"], [otherEventType]);
	client.setQueryData(["ticket_catalog", "7"], { eventId: 7, categories: [] });
	client.setQueryData(["ticket_catalog", "9"], { eventId: 9, categories: [] });
	const unrelatedState = client.getQueryState(["ticket_types", "9"]);
	const fetchMock = vi.fn().mockResolvedValue(response(updated));
	vi.stubGlobal("fetch", fetchMock);
	const onSuccess = vi.fn(() =>
	{
		expect(client.getQueryData(["ticket_types", "7"])).toEqual([updated, other]);
	});
	const { result } = renderHook(() => ({ list: useTicketTypes(7), mutation: useMutationUpdateTicketType("9", 7, onSuccess) }), { wrapper });
	await act(async () =>
	{
		await result.current.mutation.mutateAsync({ img: null, pattern: type.pattern });
	});
	await waitFor(() => expect(result.current.list.data).toEqual([updated, other]));
	expect(client.getQueryData(["ticket_type", "9"])).toEqual(updated);
	expect(client.getQueryData(["ticket_types", "9"])).toEqual([otherEventType]);
	expect(client.getQueryState(["ticket_types", "9"])).toBe(unrelatedState);
	expect(client.getQueryState(["ticket_catalog", "7"])?.isInvalidated).toBe(true);
	expect(client.getQueryState(["ticket_catalog", "9"])?.isInvalidated).toBe(false);
	expect(onSuccess).toHaveBeenCalledTimes(1);
	expect(fetchMock).toHaveBeenCalledTimes(1);
	expect(fetchMock).toHaveBeenCalledWith("/api/ticket_types/9", expect.objectContaining({ method: "POST" }));
});

test("editing a ticket design preserves a newer design of another type in the mounted list", async () =>
{
	const { client, wrapper } = setup();
	const type = { ...ticketTypeFixture({ id: 9 }), pattern: { width: 100, height: 100, objects: [] } };
	const other = { ...type, id: 10 };
	const newerOther = { ...other, imageId: 43 };
	client.setQueryData(["ticket_types", "7"], [type, other], { updatedAt: 100 });
	client.setQueryData(["ticket_type", "10"], newerOther, { updatedAt: 200 });
	const updated = { ...type, imageId: 42 };
	vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response(updated)));
	const { result } = renderHook(() => ({ list: useTicketTypes(7), mutation: useMutationUpdateTicketType(9, 7) }), { wrapper });
	await act(async () => { await result.current.mutation.mutateAsync({ img: null, pattern: type.pattern }); });
	await waitFor(() => expect(result.current.list.data?.[0]).toEqual(updated));
	expect(client.getQueryData(["ticket_type", "9"])).toEqual(updated);
	expect(client.getQueryData(["ticket_type", "10"])).toEqual(newerOther);
});

test("scanner authorization still runs when event details are cached", async () =>
{
	const { client, wrapper } = setup();
	client.setQueryData(["event", "7"], eventFixture({ id: 7, name: "Private" }));
	const fetchMock = vi.fn().mockResolvedValue(response({ msg: "Forbidden" }, 403));
	vi.stubGlobal("fetch", fetchMock);
	const { result } = renderHook(() => useScannerEvent(7), { wrapper });
	await waitFor(() => expect(result.current.isError).toBe(true));
	expect(result.current.data).toBeUndefined();
	expect(fetchMock).toHaveBeenCalledWith("/api/scanner_events/7", expect.objectContaining({ method: "GET" }));
});

test("inactive scanner events use an explicit state and a stable error code", async () =>
{
	const { wrapper } = setup();
	vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({ msg: "Мероприятие неактивно", code: "event_inactive" }, 403)));
	const { result } = renderHook(() => useScannerEvent(7), { wrapper });
	await waitFor(() => expect(result.current.isSuccess).toBe(true));
	expect(result.current.data).toEqual({ status: "inactive" });
});

test("log navigation uses prefetched adjacent pages without requesting negative pages", async () =>
{
	const fetchMock = vi.fn().mockImplementation(() => Promise.resolve(response([])));
	vi.stubGlobal("fetch", fetchMock);
	const { client, wrapper } = setup();
	const { rerender } = renderHook(({ page }) => useLog(page, 3), { wrapper, initialProps: { page: 0 } });
	await waitFor(() => expect(client.getQueryState(["log", 1])?.status).toBe("success"));
	expect(fetchMock.mock.calls.map(([url]) => url)).toEqual(expect.arrayContaining(["/api/debug/log?p=0", "/api/debug/log?p=1"]));
	rerender({ page: 1 });
	await waitFor(() => expect(client.getQueryState(["log", 2])?.status).toBe("success"));
	rerender({ page: 2 });
	expect(fetchMock.mock.calls.some(([url]) => url.endsWith("p=3"))).toBe(false);
	expect(fetchMock.mock.calls.filter(([url]) => url == "/api/debug/log?p=1")).toHaveLength(1);
	expect(fetchMock.mock.calls.some(([url]) => url.includes("p=-"))).toBe(false);
});

test("clearing and refreshing the log reloads its adjacent page", async () =>
{
	const fetchMock = vi.fn().mockImplementation(() => Promise.resolve(response([])));
	vi.stubGlobal("fetch", fetchMock);
	const { client, wrapper } = setup();
	const { result } = renderHook(() => ({ log: useLog(0, 2), clear: useLogCacheClear() }), { wrapper });
	await waitFor(() => expect(client.getQueryState(["log", 1])?.status).toBe("success"));
	await act(async () =>
	{
		result.current.clear();
		await result.current.log.refetch();
	});
	await waitFor(() => expect(fetchMock.mock.calls.filter(([url]) => url == "/api/debug/log?p=1")).toHaveLength(2));
});

test("creating and deleting tickets refreshes statistics and updates the loaded list", async () =>
{
	const { client, wrapper } = setup();
	client.setQueryData(["tickets", "7"], []);
	client.setQueryData(["ticket_stats", "7"], []);
	const ticket = ticketResponseFixture({ typeId: 9 });
	const fetchMock = vi.fn().mockImplementation((url, options) =>
	{
		if (url == "/api/tickets" && options.method == "POST") return Promise.resolve(response(ticket));
		if (url == "/api/tickets/1") return Promise.resolve(response({ msg: "ok" }));
		return Promise.resolve(response([statsFixture({ typeId: 9, count: 1 })]));
	});
	vi.stubGlobal("fetch", fetchMock);
	const { result } = renderHook(() => ({ stats: useTicketStats(7), add: useMutationNewTicket(), remove: useMutationDeleteTicket("7") }), { wrapper });
	await act(async () => { await result.current.add.mutateAsync({ requestId: "5b395e70-6960-4dc1-b696-c039a948cf55", typeId: 9, eventId: 7, code: "ABC", personName: "Test", personLink: "", promocode: "" }); });
	expect(client.getQueryData(["tickets", "7"])).toMatchObject([{ id: 1, createdDate: new Date(ticket.createdDate) }]);
	await waitFor(() => expect(result.current.stats.data?.[0]?.count).toBe(1));
	await act(async () => { await result.current.remove.mutateAsync(1); });
	expect(client.getQueryData(["tickets", "7"])).toEqual([]);
	expect(fetchMock.mock.calls.filter(([url]) => url == "/api/events/7/tickets_stats")).toHaveLength(2);
});

test("deleting a ticket type removes its cached detail", async () =>
{
	const { client, wrapper } = setup();
	const type = ticketTypeFixture({ id: 9, price: 0 });
	client.setQueryData(["ticket_types", "7"], [type]);
	client.setQueryData(["ticket_type", "9"], type);
	vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({ eventId: 7, categories: [{ id: 1, name: "Standard", variants: [{ ...type, deleted: true, available: false }] }] })));
	const { result } = renderHook(() => useMutationUpdateCatalog(7), { wrapper });
	await act(async () => { await result.current.mutateAsync({ categoryChanges: [], typeChanges: [{ id: 9, action: "delete" }] }); });
	expect(client.getQueryData(["ticket_type", "9"])).toBeUndefined();
	expect(client.getQueryState(["ticket_types", "7"])?.isInvalidated).toBe(true);
});

test("deleting staff removes them from loaded event lists", async () =>
{
	const { client, wrapper } = setup();
	const staff = { id: 1, name: "Test", login: "test", roles: [], operations: [] };
	client.setQueryData(["staff"], [staff]);
	client.setQueryData(["staff", "7"], [staff]);
	vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({ msg: "ok" })));
	const { result } = renderHook(() => ({ list: useStaffEvent(7), remove: useMutationDeleteStaff(1) }), { wrapper });
	await act(async () => { await result.current.remove.mutateAsync(); });
	expect(client.getQueryData(["staff", "7"])).toEqual([]);
	await waitFor(() => expect(result.current.list.data).toEqual([]));
	expect(client.getQueryData(["staff"])).toEqual([]);
});

test("item queries do not request missing or invalid route IDs", () =>
{
	const { wrapper } = setup();
	const fetchMock = vi.fn();
	vi.stubGlobal("fetch", fetchMock);
	renderHook(() => ({ event: useEvent("undefined"), tickets: useTickets(""), types: useTicketTypes(-1) }), { wrapper });
	expect(fetchMock).not.toHaveBeenCalled();
});
