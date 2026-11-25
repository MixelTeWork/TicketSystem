import { useQuery } from "@tanstack/react-query";
import { ApiError } from "./dataTypes";
import { useHasPermission } from "./operations";
import { useSessionVersion } from "./session";
import { parseUtcDate } from "../utils/dates";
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
	expiresAt: string;
}
export interface PromoCodeUpdate extends PromoCodeInput { enabled: boolean; }
export interface PromoCodeData extends PromoCodeUpdate
{
	id: number;
	eventId: number;
	version: number;
	usage: { paid: number; held: number; remaining: number };
}

export const queryKeyPromoCodes = (eventId: ItemId) => ["promo_codes", String(eventId)];
const url = (eventId: ItemId) => `/api/events/${eventId}/promo_codes`;

export function parsePromoCode(data: PromoCodeData): PromoCodeData
{
	if (!data || !Number.isInteger(data.id) || !Number.isInteger(data.eventId) || typeof data.code != "string" || !["percent", "fixed"].includes(data.kind) || !Number.isInteger(data.value) || data.value < 1 || data.value > 2147483647 || (data.kind == "percent" && data.value > 100) || !Number.isInteger(data.maxUses) || data.maxUses < 0 || data.maxUses > 2147483647 || typeof data.enabled != "boolean" || !Number.isInteger(data.version) || !data.usage || [data.usage.paid, data.usage.held, data.usage.remaining].some(value => !Number.isInteger(value) || value < 0))
		throw new ApiError("Некорректный ответ промокода");
	parseUtcDate(data.expiresAt);
	return data;
}

export function usePromoCodes(eventId: ItemId)
{
	const version = useSessionVersion();
	const allowed = useHasPermission("get_promo_codes");
	const enabled = allowed && Number.isInteger(Number(eventId)) && Number(eventId) > 0;
	const query = useQuery({
		queryKey: [...queryKeyPromoCodes(eventId), version],
		queryFn: async ({ signal }) =>
		{
			const data = await fetchJsonGet<PromoCodeData[]>(url(eventId), signal);
			if (!Array.isArray(data)) throw new ApiError("Некорректный ответ списка промокодов");
			return data.map(parsePromoCode);
		},
		enabled,
		staleTime: 0,
		gcTime: 5 * 60 * 1000,
	});
	return { ...query, data: enabled && query.isSuccess && !query.isFetching ? query.data : undefined };
}

export function useMutationCreatePromoCode(eventId: ItemId, onSuccess?: () => void)
{
	const useCreate = stdMutation<PromoCodeInput, PromoCodeData, PromoCodeData>(url(eventId), client => queryInvalidate(client, queryKeyPromoCodes(eventId), false), undefined, parsePromoCode);
	return useCreate(onSuccess);
}

export function useMutationUpdatePromoCode(eventId: ItemId, promoId: ItemId, onSuccess?: () => void)
{
	const useUpdate = stdMutation<PromoCodeUpdate, PromoCodeData, PromoCodeData>(`${url(eventId)}/${promoId}`, client => queryInvalidate(client, queryKeyPromoCodes(eventId), false), undefined, parsePromoCode);
	return useUpdate(onSuccess);
}
