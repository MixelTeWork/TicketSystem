import type { TicketPattern } from "../components/TicketEditor/types";
import { queryInvalidate, queryListUpdateItem, useQueryListItems, itemQuery, type ItemId } from "../utils/query";
import { stdMutation, itemMutation } from "../utils/mutations";
import { queryKey as ticketsKey, queryKeyStats, queryKeyPages } from "./tickets";
import { useQueryClient } from "@tanstack/react-query";
import { fetchJsonGet } from "../utils/fetch";
import { ApiError } from "./dataTypes";

const url = "/api/ticket_types";
export const queryKey = (id: ItemId) => ["ticket_type", `${id}`];
export const queryKeyList = (id: ItemId) => ["ticket_types", `${id}`];
export const queryKeyCatalog = (id: ItemId) => ["ticket_catalog", `${id}`];

export interface TicketPreview { image: string | null; warnings: string[]; }
export const getTicketPreview = (typeId: number, signal?: AbortSignal) => fetchJsonGet<TicketPreview>(`${url}/${typeId}/preview`, signal);
const useTypes = itemQuery<TicketType[]>(queryKeyList, id => `/api/events/${id}/ticket_types`, { batch: true });
export function useTicketTypes(eventId: ItemId, options?: { enabled?: boolean })
{
	const query = useTypes(eventId, options);
	useQueryListItems(query.data, query.dataUpdatedAt, queryKey);
	return query;
}
export const useTicketType = itemQuery<TicketType>(queryKey, url);
export const useTicketCatalog = itemQuery<TicketCatalog>(queryKeyCatalog, id => `/api/events/${id}/ticket_categories`);
export interface CatalogVariant extends TicketType { deleted: boolean; available: boolean; }
export interface TicketCategory { id: number; name: string; variants: CatalogVariant[]; }
export interface TicketCatalog { eventId: number; categories: TicketCategory[]; }
export interface CatalogChanges
{
	categoryChanges: ({ action: "add", clientId: string, name: string } | { action: "update", id: number, name: string } | { action: "delete", id: number })[];
	typeChanges: (
		| { action: "add", name: string, categoryRef: { id: number } | { clientId: string }, dayOffsets: number[], price: number | null, quantity: number | null, onlineSaleEnabled?: boolean }
		| { action: "update", id: number, name?: string, price?: number | null, quantity?: number | null, onlineSaleEnabled?: boolean }
		| { action: "delete", id: number }
	)[];
}
export function useMutationUpdateCatalog(eventId: ItemId, onSuccess?: () => void)
{
	const client = useQueryClient();
	const useUpdate = stdMutation<CatalogChanges, TicketCatalog>(`/api/events/${eventId}/ticket_types`, (client, data, input) =>
	{
		const previous = client.getQueryData<TicketCatalog>(queryKeyCatalog(eventId));
		for (const category of previous?.categories ?? [])
			if (input.categoryChanges.some(change => change.action == "delete" && change.id == category.id))
				for (const variant of category.variants) client.removeQueries({ queryKey: queryKey(variant.id), exact: true });
		client.setQueryData(queryKeyCatalog(eventId), data);
		for (const variant of data.categories.flatMap(category => category.variants))
			if (variant.deleted) client.removeQueries({ queryKey: queryKey(variant.id), exact: true });
		void client.invalidateQueries({ queryKey: ["ticket_type"] });
		return Promise.all([queryKeyList(eventId), ticketsKey(eventId), queryKeyStats(eventId), queryKeyPages(eventId)].map(key => queryInvalidate(client, key, false)));
	});
	return useUpdate(onSuccess, error =>
	{
		if (error instanceof ApiError && error.code == "catalog_outdated")
		{
			void queryInvalidate(client, queryKeyCatalog(eventId));
			void client.invalidateQueries({ queryKey: ["event", String(eventId)], exact: true });
		}
	});
}
export function useMutationUpdateTicketType(typeId: ItemId, eventId: ItemId, onSuccess?: (result: TicketType) => void)
{
	const useUpdate = itemMutation<UpdateTicketTypeData, TicketType>(url, (client, data) =>
	{
		client.setQueryData(queryKey(data.id), data);
		queryListUpdateItem(client, queryKeyList(eventId), data);
		void queryInvalidate(client, queryKeyCatalog(eventId));
	});
	return useUpdate(typeId, onSuccess);
}

export interface UpdateTicketTypeData
{
	img: ImgData | null,
	pattern: TicketPattern,
}

export interface ImgData
{
	data: string,
	name: string,
	accessEventId: number,
}

export interface TicketType
{
	id: number,
	name: string,
	price: number | null,
	imageId: number | null,
	pattern: TicketPattern | null,
	categoryId: number,
	dayOffsets: number[],
	validDates: string[],
	quantity: number | null,
	onlineSaleEnabled: boolean,
}
