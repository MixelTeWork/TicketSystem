import { QueryClientProvider, type QueryClient } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { afterEach, expect, test, vi } from "vitest";
import { createQueryClient } from "./queryClient";
import { ApiError } from "./dataTypes";
import { parseTicketResponse, useTicketPurchase } from "./tickets";
import type { User } from "./user";
import { ticketResponseFixture } from "../test/fixtures";

test("parses timestamps without mutating the required ticket DTO", () =>
{
	const response = ticketResponseFixture({ checkins: [{ eventDayId: 1, dayOffset: 0, dayDate: "2026-10-26", checkedAt: "2026-10-26T13:00:00Z", checkedById: null, checkedBy: null }] });
	const ticket = parseTicketResponse(response);
	expect(ticket.createdDate).toBeInstanceOf(Date);
	expect(ticket.checkins[0].checkedAt).toEqual(new Date("2026-10-26T13:00:00Z"));
	expect(response.checkins[0].checkedAt).toBe("2026-10-26T13:00:00Z");
});
test("retains historical unknown times and actors", () =>
{
	const ticket = parseTicketResponse(ticketResponseFixture({ checkins: [{ eventDayId: 1, dayOffset: 0, dayDate: "2026-10-26", checkedAt: null, checkedById: null, checkedBy: null }] }));
	expect(ticket.checkins[0].checkedAt).toBeNull();
	expect(ticket.checkins[0].checkedBy).toBeNull();
});
test("rejects malformed known timestamps", () =>
{
	expect(() => parseTicketResponse(ticketResponseFixture({ createdDate: "invalid" }))).toThrow();
});

const clients: QueryClient[] = [];
const purchase = { orderNumber: "00000017", buyerEmail: "buyer@example.org", bankOrderId: "BANK-1", bankPosition: 2, basePrice: 1000, discountAmount: 200, finalPrice: 800, promoCode: "SALE" };
const user: User = { auth: true, id: 1, name: "Manager", login: "manager", roles: ["manager"], operations: ["page_events"] };

function setup(operations = user.operations)
{
	const client = createQueryClient({ queries: { retry: false } });
	clients.push(client);
	client.setQueryData(["user"], { ...user, operations });
	const wrapper = ({ children }: { children: ReactNode }) => createElement(QueryClientProvider, { client }, children);
	return { client, wrapper };
}

afterEach(() =>
{
	cleanup(); clients.splice(0).forEach(client => client.clear()); vi.unstubAllGlobals();
});

test("purchase details use a separate GET and finite private cache despite infinite app defaults", async () =>
{
	const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify(purchase)));
	vi.stubGlobal("fetch", fetchMock);
	const { client, wrapper } = setup();
	const { result } = renderHook(() => useTicketPurchase(5), { wrapper });
	await waitFor(() => expect(result.current.data).toEqual(purchase));
	expect(fetchMock).toHaveBeenCalledWith("/api/tickets/5/purchase", expect.objectContaining({ method: "GET", signal: expect.any(AbortSignal) }));
	const query = client.getQueryCache().find({ queryKey: ["ticket_purchase", "5"], exact: false });
	expect(query?.options).toMatchObject({ staleTime: 0, gcTime: 0 });
});

test.each([403, 404])("hides previously loaded purchase details after an access recheck returns %s", async status =>
{
	let finish!: (response: Response) => void;
	const fetchMock = vi.fn().mockResolvedValueOnce(new Response(JSON.stringify(purchase))).mockImplementationOnce(() => new Promise<Response>(resolve => { finish = resolve; }));
	vi.stubGlobal("fetch", fetchMock);
	const { wrapper } = setup();
	const { result } = renderHook(() => useTicketPurchase(5), { wrapper });
	await waitFor(() => expect(result.current.data?.buyerEmail).toBe(purchase.buyerEmail));
	let recheck!: ReturnType<typeof result.current.refetch>;
	act(() => { recheck = result.current.refetch(); });
	await waitFor(() => expect(result.current.isFetching).toBe(true));
	expect(result.current.data).toBeUndefined();
	await act(async () =>
	{
		finish(new Response(JSON.stringify({ msg: "Доступ закрыт" }), { status }));
		await recheck;
	});
	await waitFor(() => expect(result.current.isError).toBe(true));
	expect(result.current.error).toBeInstanceOf(ApiError);
	expect(result.current.error).toMatchObject({ status });
	expect(result.current.data).toBeUndefined();
});

test("a permission change immediately hides purchase data and does not send another purchase query", async () =>
{
	const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify(purchase)));
	vi.stubGlobal("fetch", fetchMock);
	const { client, wrapper } = setup();
	const { result } = renderHook(() => useTicketPurchase(5), { wrapper });
	await waitFor(() => expect(result.current.data).toEqual(purchase));
	await act(async () => { client.setQueryData(["user"], { ...user, operations: [] }); });
	await waitFor(() => expect(result.current.data).toBeUndefined());
	expect(fetchMock).toHaveBeenCalledOnce();
});

test("scanner permission alone does not request purchase metadata", () =>
{
	const fetchMock = vi.fn();
	vi.stubGlobal("fetch", fetchMock);
	const { wrapper } = setup(["scan_tickets"]);
	const { result } = renderHook(() => useTicketPurchase(5), { wrapper });
	expect(result.current.data).toBeUndefined();
	expect(fetchMock).not.toHaveBeenCalled();
});
