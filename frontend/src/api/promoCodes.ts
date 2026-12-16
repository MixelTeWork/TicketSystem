import { useQuery } from "@tanstack/react-query";
import { useHasPermission } from "./operations";
import { ApiError } from "./dataTypes";
import { useSessionVersion } from "./session";
import { fetchJsonGet } from "../utils/fetch";
import { stdMutation } from "../utils/mutations";
import { queryInvalidate, type ItemId } from "../utils/query";

export type PromoKind = "percent" | "fixed";
export interface PromoCodeInput
{
	code: string;
	kind: PromoKind;
	value: number;
	maxUses: number;
	expiresAt: string | null;
}
export interface PromoCodeUpdate extends PromoCodeInput { enabled: boolean; version: number; }
export interface PromoCodeData extends PromoCodeUpdate
{
	id: number;
	eventId: number;
	usage: { paid: number; held: number; remaining: number };
}

export const queryKeyPromoCodes = (eventId: ItemId) => ["promo_codes", String(eventId)];
const url = (eventId: ItemId) => `/api/events/${eventId}/promo_codes`;

export function usePromoCodes(eventId: ItemId)
{
	const version = useSessionVersion();
	const allowed = useHasPermission("get_promo_codes");
	const enabled = allowed && Number.isInteger(Number(eventId)) && Number(eventId) > 0;
	const query = useQuery({
		queryKey: [...queryKeyPromoCodes(eventId), version],
		queryFn: ({ signal }) => fetchJsonGet<PromoCodeData[]>(url(eventId), signal),
		enabled,
		staleTime: Infinity,
		refetchOnWindowFocus: false,
		refetchOnReconnect: false,
		gcTime: 5 * 60 * 1000,
	});
	const unavailable = query.error instanceof ApiError && [401, 403, 404, 409].includes(query.error.status ?? 0);
	return { ...query, data: enabled && !unavailable ? query.data : undefined };
}

export function useMutationCreatePromoCode(eventId: ItemId, onSuccess?: () => void)
{
	const useCreate = stdMutation<PromoCodeInput, PromoCodeData>(url(eventId), client => queryInvalidate(client, queryKeyPromoCodes(eventId), false));
	return useCreate(onSuccess);
}

export function useMutationUpdatePromoCode(eventId: ItemId, promoId: ItemId, onSuccess?: () => void)
{
	const useUpdate = stdMutation<PromoCodeUpdate, PromoCodeData>(`${url(eventId)}/${promoId}`, client => queryInvalidate(client, queryKeyPromoCodes(eventId), false));
	return useUpdate(onSuccess);
}
