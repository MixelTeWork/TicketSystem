import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { eventFixture } from "../../test/fixtures";
import EditTicketTypesForm from "./EditTicketTypesForm";
import type { EventData } from "../../api/events";

const clients: QueryClient[] = [];
afterEach(() =>
{
	cleanup();
	clients.splice(0).forEach(client => client.clear());
	vi.unstubAllGlobals();
});

const event: EventData = { onlineSalesConfigured: true, id: 7, name: "Два", date: "2026-10-31", active: true, endDate: "2026-11-01", dayCount: 2, days: [{ id: 1, dayOffset: 0, date: "2026-10-31" }, { id: 2, dayOffset: 1, date: "2026-11-01" }] };

test.each(["Стандарт", "Я".repeat(56), "Я".repeat(57), "Я".repeat(64)])("names the new full festival variant after %s", name =>
{
	const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } });
	clients.push(client);
	client.setQueryData(["ticket_catalog", "7"], { eventId: 7, categories: [{ id: 4, name, variants: [] }] });
	render(<QueryClientProvider client={client}><EditTicketTypesForm eventId={7} event={event} open /></QueryClientProvider>);
	fireEvent.click(screen.getByLabelText("Все дни"));
	expect(screen.getByDisplayValue(`${name.slice(0, 56)} Все дни`)).toBeTruthy();
});

test("orders new variants by day across a month boundary regardless of selection order", () =>
{
	const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } });
	clients.push(client);
	client.setQueryData(["ticket_catalog", "7"], { eventId: 7, categories: [{ id: 4, name: "Вход", variants: [] }] });
	render(<QueryClientProvider client={client}><EditTicketTypesForm eventId={7} event={event} open /></QueryClientProvider>);
	const [first, second, both] = screen.getAllByRole("checkbox");
	fireEvent.click(both);
	fireEvent.change(screen.getByLabelText("Цена вида билета 1"), { target: { value: "500" } });
	fireEvent.click(second);
	fireEvent.click(first);
	expect(screen.getAllByLabelText(/Название вида билета/).map(field => (field as HTMLInputElement).value))
		.toEqual(["Вход 31", "Вход 01", "Вход Все дни"]);
	expect(screen.getByDisplayValue("500")).toBe(screen.getByLabelText("Цена вида билета 3"));
});

test("waits for the invalidated catalog and only submits edits made to the original draft", async () =>
{
	const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } });
	clients.push(client);
	const catalog = (price: number) => ({
		eventId: 7, categories: [{ id: 4, name: "Стандарт", variants: [{
			id: 9, categoryId: 4, name: "Стандарт", price, quantity: null, dayOffsets: [0], deleted: false, onlineSaleEnabled: false,
		}] }],
	});
	const key = ["ticket_catalog", "7"];
	client.setQueryData(key, catalog(100));
	await client.invalidateQueries({ queryKey: key });
	let finish!: (response: Response) => void;
	const fetchMock = vi.fn().mockReturnValueOnce(new Promise<Response>(resolve => { finish = resolve; })).mockResolvedValue(new Response(JSON.stringify(catalog(200))));
	vi.stubGlobal("fetch", fetchMock);
	const view = render(<QueryClientProvider client={client}><EditTicketTypesForm eventId={7} event={event} open /></QueryClientProvider>);
	expect(screen.queryByDisplayValue("100")).toBeNull();
	finish(new Response(JSON.stringify(catalog(150))));
	expect(await screen.findByDisplayValue("150")).toBeTruthy();
	fireEvent.change(screen.getByLabelText("Название вида билета 1"), { target: { value: "Вход" } });
	client.setQueryData(key, catalog(200));
	view.rerender(<QueryClientProvider client={client}><EditTicketTypesForm eventId={7} event={event} open /></QueryClientProvider>);
	fireEvent.click(screen.getByRole("button", { name: "Сохранить" }));
	await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
	expect(JSON.parse(fetchMock.mock.calls[1][1].body).typeChanges).toEqual([{ action: "update", id: 9, name: "Вход" }]);
});

test("restores the original deleted days variant without changing its saved settings", async () =>
{
	const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } });
	clients.push(client);
	const variant = { id: 9, categoryId: 4, name: "Ручное имя", price: 0, quantity: 25, dayOffsets: [0, 1], validDates: ["2026-10-31", "2026-11-01"], imageId: 12, pattern: null, deleted: true, available: false, onlineSaleEnabled: false };
	const catalog = { eventId: 7, categories: [{ id: 4, name: "Обычный", variants: [variant] }] };
	client.setQueryData(["ticket_catalog", "7"], catalog);
	client.setQueryData(["ticket_types", "7"], []);
	const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ ...catalog, categories: [{ ...catalog.categories[0], variants: [{ ...variant, deleted: false, available: true }] }] })));
	vi.stubGlobal("fetch", fetchMock);
	render(<QueryClientProvider client={client}><EditTicketTypesForm eventId={7} event={event} open /></QueryClientProvider>);
	fireEvent.click(screen.getByLabelText("Все дни"));
	expect((screen.getByLabelText("Название вида билета 1") as HTMLInputElement).value).toBe("Ручное имя");
	expect((screen.getByLabelText("Цена вида билета 1") as HTMLInputElement).value).toBe("0");
	expect((screen.getByLabelText("Количество вида билета 1") as HTMLInputElement).value).toBe("25");
	fireEvent.click(screen.getByRole("button", { name: "Сохранить" }));
	await waitFor(() => expect(fetchMock).toHaveBeenCalledOnce());
	expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({ categoryChanges: [], typeChanges: [{ action: "add", categoryRef: { id: 4 }, dayOffsets: [0, 1], name: "Ручное имя", price: 0, quantity: 25, onlineSaleEnabled: false }] });
	expect(client.getQueryData(["ticket_types", "7"])).toEqual([]);
});

test("saving the one-day editor preserves hidden second-day variants and their quota", async () =>
{
	const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } });
	clients.push(client);
	const base = { categoryId: 4, price: 100, quantity: 20, imageId: null, pattern: null, deleted: false, onlineSaleEnabled: false };
	const catalog = { eventId: 7, categories: [{ id: 4, name: "Обычный", variants: [{ ...base, id: 9, name: "Первый", dayOffsets: [0], validDates: ["2026-10-31"], available: true }, { ...base, id: 10, name: "Оба", dayOffsets: [0, 1], validDates: ["2026-10-31", "2026-11-01"], available: false }] }] };
	client.setQueryData(["ticket_catalog", "7"], catalog);
	const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify(catalog)));
	vi.stubGlobal("fetch", fetchMock);
	render(<QueryClientProvider client={client}><EditTicketTypesForm eventId={7} event={eventFixture({ onlineSalesConfigured: true })} open /></QueryClientProvider>);
	expect(screen.queryByDisplayValue("Оба")).toBeNull();
	fireEvent.change(screen.getByLabelText("Название вида билета 1"), { target: { value: "Новое имя" } });
	fireEvent.click(screen.getByRole("button", { name: "Сохранить" }));
	await waitFor(() => expect(fetchMock).toHaveBeenCalledOnce());
	expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({ categoryChanges: [], typeChanges: [{ action: "update", id: 9, name: "Новое имя" }] });
});

test.each(["name first", "price first"])("keeps both ticket type changes when editing %s", async order =>
{
	const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } });
	clients.push(client);
	const type = { id: 9, name: "Standard", price: 100, imageId: null, pattern: null, onlineSaleEnabled: false };
	const category = { id: 4, name: "Standard", variants: [{ ...type, categoryId: 4, dayOffsets: [0], validDates: ["2026-10-26"], quantity: null, deleted: false, available: true }] };
	client.setQueryData(["ticket_catalog", "7"], { eventId: 7, categories: [category] });
	const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ eventId: 7, categories: [category] })));
	vi.stubGlobal("fetch", fetchMock);
	render(<QueryClientProvider client={client}><EditTicketTypesForm eventId={7} event={eventFixture({ onlineSalesConfigured: true })} open /></QueryClientProvider>);
	const name = screen.getByDisplayValue("Standard");
	const price = screen.getByDisplayValue("100");
	const changeName = () => fireEvent.change(name, { target: { value: "Free" } });
	const changePrice = () => fireEvent.change(price, { target: { value: "0" } });
	if (order == "name first") { changeName(); changePrice(); }
	else { changePrice(); changeName(); }
	fireEvent.click(screen.getByRole("button", { name: "Сохранить" }));
	await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
	expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({ categoryChanges: [], typeChanges: [{ id: 9, name: "Free", price: 0, action: "update" }] });
});

test("new ticket types stay out of online sale until explicitly selected", async () =>
{
	const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } });
	clients.push(client);
	client.setQueryData(["ticket_catalog", "7"], { eventId: 7, categories: [] });
	const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ eventId: 7, categories: [] })));
	vi.stubGlobal("fetch", fetchMock);
	render(<QueryClientProvider client={client}><EditTicketTypesForm eventId={7} event={eventFixture({ onlineSalesConfigured: true })} open /></QueryClientProvider>);
	fireEvent.click(screen.getByRole("button", { name: /Добавить вид/ }));
	expect((screen.getByLabelText("Разрешить онлайн-покупку: вид билета 1") as HTMLInputElement).checked).toBe(false);
	fireEvent.change(screen.getByLabelText("Название вида билета 1"), { target: { value: "Новый" } });
	fireEvent.click(screen.getByRole("button", { name: "Сохранить" }));
	await waitFor(() => expect(fetchMock).toHaveBeenCalledOnce());
	expect(JSON.parse(fetchMock.mock.calls[0][1].body).typeChanges).toEqual([expect.objectContaining({ action: "add", onlineSaleEnabled: false })]);
});

test("an event without connected sales has no online sale controls", async () =>
{
	const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } });
	clients.push(client);
	client.setQueryData(["ticket_catalog", "7"], { eventId: 7, categories: [] });
	render(<QueryClientProvider client={client}><EditTicketTypesForm eventId={7} event={eventFixture()} open /></QueryClientProvider>);
	fireEvent.click(screen.getByRole("button", { name: /Добавить вид/ }));
	expect(screen.queryByLabelText("Разрешить онлайн-покупку: вид билета 1")).toBeNull();
});

test("changing online sale sends the existing catalog flag without rewriting other fields", async () =>
{
	const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } });
	clients.push(client);
	const variant = { id: 9, categoryId: 4, name: "Онлайн", price: 100, quantity: 10, imageId: null, pattern: null, dayOffsets: [0], validDates: ["2026-10-26"], deleted: false, available: true, onlineSaleEnabled: true };
	const catalog = { eventId: 7, categories: [{ id: 4, name: "Онлайн", variants: [variant] }] };
	client.setQueryData(["ticket_catalog", "7"], catalog);
	const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify(catalog)));
	vi.stubGlobal("fetch", fetchMock);
	render(<QueryClientProvider client={client}><EditTicketTypesForm eventId={7} event={eventFixture({ onlineSalesConfigured: true })} open /></QueryClientProvider>);
	expect((screen.getByLabelText("Разрешить онлайн-покупку: Онлайн") as HTMLInputElement).checked).toBe(true);
	fireEvent.click(screen.getByLabelText("Разрешить онлайн-покупку: Онлайн"));
	fireEvent.click(screen.getByRole("button", { name: "Сохранить" }));
	await waitFor(() => expect(fetchMock).toHaveBeenCalledOnce());
	expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({ categoryChanges: [], typeChanges: [{ action: "update", id: 9, onlineSaleEnabled: false }] });
});
