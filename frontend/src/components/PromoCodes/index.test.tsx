import { QueryClientProvider, type QueryClient } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { createQueryClient } from "../../api/queryClient";
import type { PromoCodeData, PromoCodeInput, PromoCodeUpdate } from "../../api/promoCodes";
import { parseMoscowDateTimeInput } from "../../utils/dates";
import PromoCodes from ".";

const clients: QueryClient[] = [];
const operations = ["get_promo_codes", "add_promo_code", "change_promo_code"];
const code: PromoCodeData = { id: 1, eventId: 7, code: "ЗИМА", kind: "percent", value: 20, maxUses: 10, expiresAt: "2030-12-01T09:30:15+00:00", enabled: true, version: 1, usage: { paid: 3, held: 2, remaining: 5 } };

function setup(rows: PromoCodeData[] = [], permissions = operations)
{
	let saved = rows;
	const user = { id: 1, name: "Manager", login: "manager", roles: ["manager"], operations: permissions };
	const fetchMock = vi.fn().mockImplementation(async (url: string, init: RequestInit) =>
	{
		if (url == "/api/user") return new Response(JSON.stringify(user));
		if (init.method == "GET") return new Response(JSON.stringify(saved));
		const data = JSON.parse(String(init.body)) as PromoCodeInput | PromoCodeUpdate;
		const updated = { ...code, ...data, enabled: "enabled" in data ? data.enabled : true };
		saved = [updated];
		return new Response(JSON.stringify(updated));
	});
	vi.stubGlobal("fetch", fetchMock);
	const client = createQueryClient({ queries: { retry: false } });
	clients.push(client);
	client.setQueryData(["user"], { auth: true, ...user });
	render(<QueryClientProvider client={client}><PromoCodes eventId={7} /></QueryClientProvider>);
	return { client, fetchMock };
}

afterEach(() =>
{
	cleanup(); clients.splice(0).forEach(client => client.clear()); vi.unstubAllGlobals();
});

test("a perpetual promo displays without converting a missing date", async () =>
{
	setup([{ ...code, expiresAt: null }]);
	expect(await screen.findByText("Бессрочно")).toBeTruthy();
	fireEvent.click(screen.getByRole("button", { name: `Изменить промокод ${code.code}` }));
	expect((screen.getByLabelText("Без ограничения срока") as HTMLInputElement).checked).toBe(true);
	expect(screen.queryByLabelText("Действует до (МСК)")).toBeNull();
});

test("shows server paid and held usage, expired and disabled codes, including an exhausted zero limit", async () =>
{
	setup([code, { ...code, id: 2, code: "СТАРЫЙ", expiresAt: "2020-01-01T00:00:00Z" }, { ...code, id: 3, code: "ВЫКЛ", enabled: false }, { ...code, id: 4, code: "НОЛЬ", maxUses: 0, usage: { paid: 0, held: 0, remaining: 0 } }]);
	expect(await screen.findByText("ЗИМА")).toBeTruthy();
	const active = within(screen.getByRole("row", { name: /^ЗИМА\s/ }));
	expect(active.getByRole("cell", { name: "3" })).toBeTruthy();
	expect(active.getByRole("cell", { name: "2" })).toBeTruthy();
	expect(active.getByRole("cell", { name: "5 / 10" })).toBeTruthy();
	expect(screen.getByText("0 / 0")).toBeTruthy();
	expect(screen.getByText("Истёк")).toBeTruthy();
	expect(screen.getByText("Отключён")).toBeTruthy();
	expect(screen.getByText("Лимит исчерпан")).toBeTruthy();
	expect(screen.getByRole("columnheader", { name: "В брони" })).toBeTruthy();
});

test.each(["percent", "fixed"] as const)("creates a %s promo code and converts the Moscow expiry to explicit UTC", async kind =>
{
	const { fetchMock } = setup();
	await screen.findByText("Промокодов пока нет");
	fireEvent.click(screen.getByRole("button", { name: /Добавить промокод/ }));
	fireEvent.change(screen.getByLabelText("Промокод"), { target: { value: "НОВЫЙ" } });
	fireEvent.change(screen.getByLabelText("Вид скидки"), { target: { value: kind } });
	const valueInput = screen.getByLabelText(kind == "percent" ? "Скидка, %" : "Скидка, ₽ на каждый билет");
	expect(valueInput.getAttribute("max")).toBe(kind == "percent" ? "100" : "2147483647");
	fireEvent.change(valueInput, { target: { value: kind == "percent" ? "25" : "300" } });
	fireEvent.change(screen.getByLabelText("Лимит билетов"), { target: { value: "0" } });
	fireEvent.change(screen.getByLabelText("Действует до (МСК)"), { target: { value: "2030-12-01T00:30:15" } });
	fireEvent.click(screen.getByRole("button", { name: "Сохранить" }));
	await waitFor(() => expect(fetchMock.mock.calls.filter(([, init]) => init.method == "POST")).toHaveLength(1));
	const [url, init] = fetchMock.mock.calls.find(([, init]) => init.method == "POST")!;
	expect(url).toBe("/api/events/7/promo_codes");
	expect(JSON.parse(String(init.body))).toEqual({ code: "НОВЫЙ", kind, value: kind == "percent" ? 25 : 300, maxUses: 0, expiresAt: "2030-11-30T21:30:15.000Z" });
	await screen.findByText("НОВЫЙ");
});

test("edits and disables an expired code without changing its expiry or historical usage", async () =>
{
	const expired = { ...code, expiresAt: "2020-01-01T23:30:15Z" };
	const { fetchMock } = setup([expired]);
	fireEvent.click(await screen.findByRole("button", { name: "Изменить промокод ЗИМА" }));
	const expiryInput = screen.getByLabelText("Действует до (МСК)") as HTMLInputElement;
	expect(parseMoscowDateTimeInput(expiryInput.value).toISOString()).toBe("2020-01-01T23:30:15.000Z");
	fireEvent.change(screen.getByLabelText("Промокод"), { target: { value: "ПЕРЕИМЕНОВАН" } });
	fireEvent.click(screen.getByLabelText("Включён"));
	fireEvent.click(screen.getByRole("button", { name: "Сохранить" }));
	await waitFor(() => expect(fetchMock.mock.calls.filter(([, init]) => init.method == "POST")).toHaveLength(1));
	const [url, init] = fetchMock.mock.calls.find(([, init]) => init.method == "POST")!;
	expect(url).toBe("/api/events/7/promo_codes/1");
	expect(JSON.parse(String(init.body))).toEqual({ code: "ПЕРЕИМЕНОВАН", kind: "percent", value: 20, maxUses: 10, expiresAt: "2020-01-01T23:30:15.000Z", enabled: false, version: 1 });
	await screen.findByText("ПЕРЕИМЕНОВАН");
});

test("a stale editor keeps the draft until the organizer explicitly loads newer terms", async () =>
{
	const { fetchMock } = setup([code]);
	fireEvent.click(await screen.findByRole("button", { name: "Изменить промокод ЗИМА" }));
	fireEvent.change(screen.getByLabelText("Лимит билетов"), { target: { value: "100" } });
	fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ msg: "Конфликт", code: "promo_outdated" }), { status: 409 }));
	fireEvent.click(screen.getByRole("button", { name: "Сохранить" }));
	const reload = await screen.findByRole("button", { name: /Загрузить актуальные условия/ });
	expect((screen.getByLabelText("Лимит билетов") as HTMLInputElement).value).toBe("100");
	expect((screen.getByRole("button", { name: "Сохранить" }) as HTMLButtonElement).disabled).toBe(true);
	fetchMock.mockResolvedValueOnce(new Response(JSON.stringify([{ ...code, enabled: false, version: 2 }])));
	fireEvent.click(reload);
	await waitFor(() => expect((screen.getByLabelText("Включён") as HTMLInputElement).checked).toBe(false));
	expect((screen.getByLabelText("Лимит билетов") as HTMLInputElement).value).toBe("10");
	fireEvent.click(screen.getByRole("button", { name: "Сохранить" }));
	await waitFor(() => expect(fetchMock.mock.calls.filter(([, init]) => init.method == "POST")).toHaveLength(2));
	const posts = fetchMock.mock.calls.filter(([, init]) => init.method == "POST");
	expect(JSON.parse(String(posts[1][1].body))).toMatchObject({ version: 2, enabled: false });
});

test("late reload of a conflicted promo cannot replace a newly opened draft", async () =>
{
	const { fetchMock } = setup([code]);
	const edit = { name: "Изменить промокод ЗИМА" };
	fireEvent.click(await screen.findByRole("button", edit));
	fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ msg: "Конфликт", code: "promo_outdated" }), { status: 409 }));
	fireEvent.click(screen.getByRole("button", { name: "Сохранить" }));
	const reload = await screen.findByRole("button", { name: /Загрузить актуальные условия/ });
	let finish!: (response: Response) => void;
	fetchMock.mockImplementationOnce(() => new Promise<Response>(resolve => { finish = resolve; }));
	fireEvent.click(reload);
	fireEvent.click(screen.getByRole("button", { name: "Отмена" }));
	fireEvent.click(screen.getByRole("button", edit));
	fireEvent.change(screen.getByLabelText("Промокод"), { target: { value: "ЧЕРНОВИК" } });
	finish(new Response(JSON.stringify([{ ...code, enabled: false, version: 2 }])));
	await screen.findByText("Отключён");
	expect(screen.getByDisplayValue("ЧЕРНОВИК")).toBeTruthy();
});

test("no promo read permission keeps the section and request absent", () =>
{
	const { fetchMock } = setup([], ["page_events", "add_promo_code"]);
	expect(screen.queryByText("Промокоды")).toBeNull();
	expect(fetchMock).not.toHaveBeenCalled();
});

test("read-only promo access shows usage with no create or change action", async () =>
{
	setup([code], ["get_promo_codes"]);
	await screen.findByText("ЗИМА");
	expect(screen.queryByRole("button", { name: /Добавить промокод/ })).toBeNull();
	expect(screen.queryByRole("button", { name: /Изменить промокод/ })).toBeNull();
});

test("a failed access refresh hides old promo rows", async () =>
{
	const { fetchMock } = setup([code]);
	await screen.findByText("ЗИМА");
	fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ msg: "Нет доступа" }), { status: 403 }));
	fireEvent.click(screen.getByRole("button", { name: "Обновить промокоды" }));
	await screen.findByRole("alert");
	expect(screen.queryByText("ЗИМА")).toBeNull();
});

test("a pending promo save disables its fields and a server conflict keeps the draft editable", async () =>
{
	const { fetchMock } = setup([code]);
	fireEvent.click(await screen.findByRole("button", { name: "Изменить промокод ЗИМА" }));
	fireEvent.change(screen.getByLabelText("Промокод"), { target: { value: "КОНФЛИКТ" } });
	let finish!: (response: Response) => void;
	fetchMock.mockImplementationOnce(() => new Promise<Response>(resolve => { finish = resolve; }));
	fireEvent.click(screen.getByRole("button", { name: "Сохранить" }));
	await waitFor(() => expect((screen.getByRole("button", { name: "Сохранить" }) as HTMLButtonElement).disabled).toBe(true));
	expect((screen.getByLabelText("Промокод").closest("fieldset") as HTMLFieldSetElement).disabled).toBe(true);
	finish(new Response(JSON.stringify({ msg: "Промокод уже существует", code: "promo_code_conflict" }), { status: 409 }));
	expect(await screen.findByText("Промокод уже существует")).toBeTruthy();
	expect((screen.getByLabelText("Промокод") as HTMLInputElement).value).toBe("КОНФЛИКТ");
	expect((screen.getByRole("button", { name: "Сохранить" }) as HTMLButtonElement).disabled).toBe(false);
});
