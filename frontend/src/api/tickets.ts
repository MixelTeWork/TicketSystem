import { parseUtcDate } from "../utils/dates";
import type { EventData } from "./events";
import { keepPreviousData, useQuery, type QueryClient } from "@tanstack/react-query";
import { fetchJsonGet, fetchJsonPost } from "../utils/fetch";
import { queryListAddItem, queryListDeleteItem, queryListUpdateItem, queryInvalidate, itemQuery, type ItemId } from "../utils/query";
import { stdMutation, stdMutationNoRes } from "../utils/mutations";
import { useHasPermission } from "./operations";
import { useSessionVersion } from "./session";

const url = "/api/tickets";
export const queryKey = (id: ItemId) => ["tickets", `${id}`];
export const queryKeyStats = (id: ItemId) => ["ticket_stats", `${id}`];
export const queryKeyPages = (id: ItemId) => ["ticket_pages", `${id}`];
export const queryKeyTicketPurchase = (ticketId: ItemId) => ["ticket_purchase", String(ticketId)];

export interface TicketFilters
{
	search: string;
	typeId: string;
	promocode: string;
	noPromocode: boolean;
	auth: string;
	dateFrom: string;
	dateTo: string;
}
export const emptyTicketFilters: TicketFilters = { search: "", typeId: "", promocode: "", noPromocode: false, auth: "all", dateFrom: "", dateTo: "" };
export interface TicketPage
{
	items: Ticket[];
	total: number;
	count: number;
	page: number;
	pages: number;
	hasAuth: boolean;
	types: { id: number, name: string, deleted: boolean }[];
	promocodes: string[];
}

export function useTicketPage(eventId: ItemId, filters: TicketFilters, page: number, pageSize: string)
{
	return useQuery({
		queryKey: [...queryKeyPages(eventId), filters, page, pageSize],
		queryFn: async ({ signal }) =>
		{
			const body = {
				...filters,
				page,
				pageSize: pageSize == "all" ? "all" : Number(pageSize),
				typeId: filters.typeId ? Number(filters.typeId) : null,
				promocode: filters.promocode || null,
			};
			const data = await fetchJsonPost<Omit<TicketPage, "items"> & { items: ResponseTicket[] }>(`/api/events/${eventId}/tickets/page`, body, signal);
			return { ...data, pageSize, items: data.items.map(parseTicketResponse) };
		},
		enabled: Number.isInteger(Number(eventId)) && Number(eventId) > 0,
		gcTime: 5 * 60 * 1000,
		staleTime: 0,
		refetchOnWindowFocus: false,
		placeholderData: keepPreviousData,
	});
}

export function useTicketPurchase(ticketId: ItemId)
{
	const version = useSessionVersion();
	const allowed = useHasPermission("page_events");
	const enabled = allowed && Number.isInteger(Number(ticketId)) && Number(ticketId) > 0;
	const query = useQuery({
		queryKey: [...queryKeyTicketPurchase(ticketId), version],
		queryFn: ({ signal }) => fetchJsonGet<TicketPurchaseData | null>(`${url}/${ticketId}/purchase`, signal),
		enabled,
		// Check event access on each opening, without interrupting an open ticket.
		staleTime: 0,
		gcTime: 0,
		refetchOnWindowFocus: false,
		refetchOnReconnect: false,
	});
	// Event access may change without a role change. Hide buyer details until each check succeeds.
	return { ...query, data: enabled && query.isSuccess && !query.isFetching ? query.data : undefined };
}

export function parseTicketResponse(responseTicket: ResponseTicket): Ticket
{
	return { ...responseTicket, createdDate: parseUtcDate(responseTicket.createdDate), checkins: responseTicket.checkins.map(parseCheckinResponse), merchIssuedAt: responseTicket.merchIssuedAt === null ? null : parseUtcDate(responseTicket.merchIssuedAt) };
}
export function parseCheckinResponse(checkin: ResponseCheckin): TicketCheckin
{
	return { ...checkin, checkedAt: checkin.checkedAt === null ? null : parseUtcDate(checkin.checkedAt) };
}

const useTickets = itemQuery<ResponseTicket[], Ticket[]>(queryKey, id => `/api/events/${id}/tickets`, tickets => tickets.map(parseTicketResponse));
export default useTickets;
export const useTicketStats = itemQuery<TicketStats[]>(queryKeyStats, id => `/api/events/${id}/tickets_stats`, { batch: true });

function refreshEventTickets(client: QueryClient, eventId: ItemId)
{
	return Promise.all([queryInvalidate(client, queryKeyStats(eventId)), queryInvalidate(client, queryKeyPages(eventId), false)]);
}

export function updateTicketCache(client: QueryClient, ticket: Ticket)
{
	queryListUpdateItem(client, queryKey(ticket.eventId), ticket);
	return Promise.all([refreshEventTickets(client, ticket.eventId), queryInvalidate(client, queryKeyTicketPurchase(ticket.id), false)]);
}
export const useMutationNewTicket = stdMutation<NewTicketData, ResponseTicket, Ticket>(url, (client, data) =>
{
	const key = queryKey(data.eventId);
	if (client.getQueryData<Ticket[]>(key)?.some(ticket => ticket.id == data.id)) queryListUpdateItem(client, key, data);
	else queryListAddItem(client, key, data);
	return Promise.all([refreshEventTickets(client, data.eventId), queryInvalidate(client, ["events"])]);
}, undefined, parseTicketResponse);
export const useMutationUpdateTicket = stdMutation<UpdateTicketParams, ResponseTicket, Ticket>(params => `${url}/${params.ticketId}`,
	updateTicketCache, params => params.data, parseTicketResponse);
export function useMutationDeleteTicket(eventId: ItemId, onSuccess?: (id: ItemId) => void)
{
	const useDelete = stdMutationNoRes<ItemId>(id => `${url}/${id}`, (client, id) =>
	{
		queryListDeleteItem(client, queryKey(eventId), id);
		void client.cancelQueries({ queryKey: queryKeyTicketPurchase(id) });
		client.removeQueries({ queryKey: queryKeyTicketPurchase(id) });
		return Promise.all([refreshEventTickets(client, eventId), queryInvalidate(client, ["events"])]);
	}, () => undefined, "DELETE");
	return useDelete(onSuccess);
}

export interface UpdateTicketData
{
	typeId?: number;
	personName: string;
	personLink: string;
	promocode?: string;
	price?: number | null;
	allowOverLimit?: boolean;
}
export interface NewTicketData extends UpdateTicketData { eventId: number; typeId: number; promocode: string; code: string; requestId: string; }
interface UpdateTicketParams { ticketId: ItemId; data: UpdateTicketData; }

type ScanResult<TTicket, TCheckin, TSuccessCheckin = TCheckin> =
	| { operation: "entry" | "merch", success: false, errorCode: "notExist", ticket: null, event: null, checkin: null }
	| { operation: "entry" | "merch", success: false, errorCode: "event", ticket: TTicket, event: EventData, checkin: null }
	| { operation: "entry", success: false, errorCode: "date", ticket: TTicket, event: null, checkin: null }
	| { operation: "entry", success: false, errorCode: "scanned", ticket: TTicket, event: null, checkin: TCheckin }
	| { operation: "entry", success: true, errorCode: null, ticket: TTicket, event: null, checkin: TSuccessCheckin }
	| { operation: "merch", success: true, errorCode: null, ticket: TTicket, event: null, checkin: null }
	| { operation: "merch", success: false, errorCode: "merchIssued", ticket: TTicket, event: null, checkin: null };
export type ResponseCheckTicket = ScanResult<ResponseTicket, ResponseCheckin, ResponseCheckin & { checkedAt: string }>;
export type CheckTicketResult = ScanResult<Ticket, TicketCheckin, TicketCheckin & { checkedAt: Date }>;
export type ResponseTicket = Omit<Ticket, "createdDate" | "checkins" | "merchIssuedAt"> & { createdDate: string, checkins: ResponseCheckin[], merchIssuedAt: string | null };
export interface TicketCheckin { eventDayId: number; dayOffset: number; dayDate: string; checkedAt: Date | null; checkedById: number | null; checkedBy: string | null; }
export type ResponseCheckin = Omit<TicketCheckin, "checkedAt"> & { checkedAt: string | null };
export interface Ticket
{
	id: number,
	code: string,
	type: string,
	typeDeleted: boolean,
	onlinePurchase: boolean,
	typeId: number,
	eventId: number,
	createdDate: Date,
	personName: string | null,
	personLink: string | null,
	promocode: string | null,
	authOnPltf: boolean,
	price: number | null,
	dayOffsets: number[],
	validDates: string[],
	checkins: TicketCheckin[],
	merchIssuedAt: Date | null,
	merchIssuedById: number | null,
	merchIssuedBy: string | null,
}

export interface TicketStats
{
	typeId: number,
	count: number,
	scanned: number,
	authOnPltf: number,
	name: string,
	price: number | null,
	quantity: number | null,
	remaining: number | null,
	deleted: boolean,
	categoryId: number,
	categoryName: string,
	categoryDeleted: boolean,
	dayOffsets: number[],
	validDates: string[],
	merchIssued: number,
	checkinCount: number,
	byDay: { eventDayId: number, dayOffset: number, date: string, checkedIn: number, eligible: number }[],
}

export interface TicketPurchaseData
{
	orderNumber: string;
	buyerEmail: string;
	bankOrderId: string;
	bankPosition: number;
	basePrice: number;
	discountAmount: number;
	finalPrice: number;
	promoCode: string | null;
}
