import { useQuery } from "@tanstack/react-query";
import { ApiError } from "./dataTypes";
import { useHasPermission } from "./operations";
import { useSessionVersion } from "./session";
import { fetchJsonGet } from "../utils/fetch";
import type { ItemId } from "../utils/query";

export interface TicketPurchaseData
{
	orderRef: string;
	buyerEmail: string;
	bankOrderId: string;
	bankPosition: number;
	basePrice: number;
	discountAmount: number;
	finalPrice: number;
	promoCode: string | null;
}

export const queryKeyTicketPurchase = (ticketId: ItemId) => ["ticket_purchase", String(ticketId)];

export function parseTicketPurchase(data: TicketPurchaseData | null): TicketPurchaseData | null
{
	if (data === null) return null;
	if (!data || typeof data.orderRef != "string" || typeof data.buyerEmail != "string" || typeof data.bankOrderId != "string" || !Number.isInteger(data.bankPosition) || data.bankPosition < 1 || !Number.isInteger(data.basePrice) || data.basePrice < 1 || !Number.isInteger(data.discountAmount) || data.discountAmount < 0 || !Number.isInteger(data.finalPrice) || data.finalPrice < 1 || data.basePrice - data.discountAmount != data.finalPrice || !(data.promoCode === null || typeof data.promoCode == "string"))
		throw new ApiError("Некорректный ответ покупки");
	return data;
}

export function useTicketPurchase(ticketId: ItemId)
{
	const version = useSessionVersion();
	const allowed = useHasPermission("page_events");
	const enabled = allowed && Number.isInteger(Number(ticketId)) && Number(ticketId) > 0;
	const query = useQuery({
		queryKey: [...queryKeyTicketPurchase(ticketId), version],
		queryFn: async ({ signal }) => parseTicketPurchase(await fetchJsonGet<TicketPurchaseData | null>(`/api/tickets/${ticketId}/purchase`, signal)),
		enabled,
		staleTime: 0,
		gcTime: 0,
	});
	// Recheck access before showing cached purchase details, including after a focus change.
	return { ...query, data: enabled && query.isSuccess && !query.isFetching ? query.data : undefined };
}
