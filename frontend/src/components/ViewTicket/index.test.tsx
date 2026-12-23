import { focusManager, onlineManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import type { Ticket } from "../../api/tickets";
import { eventFixture, ticketFixture, ticketTypeFixture } from "../../test/fixtures";
import ViewTicket from ".";

const mocks = vi.hoisted(() => ({ render: vi.fn(), qr: vi.fn(), viewer: vi.fn(), save: vi.fn() }));
vi.mock("html2canvas", () => ({ default: mocks.render }));
vi.mock("qrcode", () => ({ default: { toDataURL: mocks.qr } }));
vi.mock("../../utils/saveCanvasAsPng", () => ({ saveCanvasAsPng: mocks.save }));
vi.mock("../TicketEditor/viewer", () => ({ default: ({ ticket }: { ticket: Ticket }) => { mocks.viewer(ticket); return <p>Макет {ticket.code}</p>; } }));
const decodeDescriptor = Object.getOwnPropertyDescriptor(HTMLImageElement.prototype, "decode");
const clients: QueryClient[] = [];
const ticket = ticketFixture({ code: "QR-1", typeId: 9, personName: "Гость", validDates: ["2026-11-04", "2026-11-05"], dayOffsets: [0, 1] });
const event = eventFixture({ name: "Фестиваль", dayCount: 2, date: "2026-11-04", endDate: "2026-11-05", days: [{ id: 1, dayOffset: 0, date: "2026-11-04" }, { id: 2, dayOffset: 1, date: "2026-11-05" }] });
const canvas = { toDataURL: () => "data:image/png;base64,TICKET" } as HTMLCanvasElement;

beforeEach(() =>
{
	Object.defineProperty(HTMLImageElement.prototype, "decode", { configurable: true, value: vi.fn().mockResolvedValue(undefined) });
	Object.defineProperty(document, "fonts", { configurable: true, value: { ready: Promise.resolve() } });
	Object.values(mocks).forEach(mock => mock.mockReset());
	mocks.qr.mockImplementation((_code, _options, callback) => callback(null, "data:image/png;base64,QR"));
	mocks.render.mockResolvedValue(canvas);
});
afterEach(() =>
{
	cleanup(); clients.splice(0).forEach(client => client.clear()); vi.unstubAllGlobals();
	focusManager.setFocused(undefined);
	onlineManager.setOnline(true);
	if (decodeDescriptor) Object.defineProperty(HTMLImageElement.prototype, "decode", decodeDescriptor);
	else Reflect.deleteProperty(HTMLImageElement.prototype, "decode");
	Reflect.deleteProperty(document, "fonts");
});
function setup(imageId: number | null | undefined)
{
	const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } });
	clients.push(client);
	if (imageId !== undefined) client.setQueryData(["ticket_type", "9"], ticketTypeFixture({ id: 9, imageId }));
	const close = vi.fn();
	const form = (value: Ticket | null = ticket) => <QueryClientProvider client={client}><ViewTicket ticket={value} event={event} close={close} /></QueryClientProvider>;
	return { client, close, form, view: render(form()) };
}

test("opens the QR ticket without a design immediately and keeps its PNG free of the organizer notice", async () =>
{
	const { close } = setup(null);
	expect(mocks.viewer).not.toHaveBeenCalled();
	expect(screen.queryByRole("button", { name: "Сгенерировать qr код" })).toBeNull();
	expect(screen.getByText(/Для этого вида билета макет не задан/)).toBeTruthy();
	expect(screen.getByText("Посетитель: Гость")).toBeTruthy();
	expect(screen.getByText("Дата: 04.11.2026, 05.11.2026")).toBeTruthy();
	fireEvent.click(await screen.findByRole("button", { name: "Сохранить PNG" }));
	expect(mocks.save).toHaveBeenCalledWith(canvas, "ticket_QR-1.png");
	expect(mocks.render.mock.calls[0][0].textContent).not.toContain("макет не задан");
	fireEvent.click(screen.getByRole("button", { name: "Закрыть" }));
	expect(close).toHaveBeenCalledOnce();
});

test("waits for the type before choosing a viewer instead of mounting a grey canvas", async () =>
{
	let finish!: (response: Response) => void;
	vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>(resolve => { finish = resolve; })));
	setup(undefined);
	expect(mocks.viewer).not.toHaveBeenCalled();
	expect(mocks.qr).not.toHaveBeenCalled();
	await act(async () => { finish(new Response(JSON.stringify(ticketTypeFixture({ id: 9 })))); });
	expect(await screen.findByRole("button", { name: "Сохранить PNG" })).toBeTruthy();
	expect(mocks.viewer).not.toHaveBeenCalled();
});

test("keeps the designed viewer and switches away from a previous plain ticket", async () =>
{
	const { client, view, form } = setup(null);
	await screen.findByRole("button", { name: "Сохранить PNG" });
	client.setQueryData(["ticket_type", "10"], ticketTypeFixture({ id: 10, imageId: 42, pattern: { width: 500, height: 300, objects: [] } }));
	view.rerender(form({ ...ticket, id: 2, typeId: 10, code: "DESIGN-2" }));
	expect(await screen.findByText("Макет DESIGN-2")).toBeTruthy();
	expect(screen.queryByText(/макет не задан/)).toBeNull();
	expect(screen.queryByAltText("Билет QR-1")).toBeNull();
	view.rerender(form(null));
	await waitFor(() => expect(document.querySelectorAll('[data-popup-open="true"]')).toHaveLength(0));
});

test.each([false, true])("shows protected purchase details outside the PNG for a designed ticket: %s", async designed =>
{
	const details = { orderNumber: "00000017", buyerEmail: "buyer@example.org", bankOrderId: "BANK-SECRET", bankPosition: 2, basePrice: 1000, discountAmount: 200, finalPrice: 800, promoCode: "ONLINE-SALE" };
	const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify(details)));
	vi.stubGlobal("fetch", fetchMock);
	const { client, view, form } = setup(null);
	await act(async () =>
	{
		client.setQueryData(["user"], { auth: true, id: 1, roles: ["manager"], operations: ["page_events"] });
		if (designed) client.setQueryData(["ticket_type", "9"], ticketTypeFixture({ id: 9, imageId: 42, pattern: { width: 500, height: 300, objects: [] } }));
	});
	view.rerender(form({ ...ticket, onlinePurchase: true }));
	expect(await screen.findByText(details.buyerEmail)).toBeTruthy();
	expect(screen.getByText(details.bankOrderId)).toBeTruthy();
	expect(screen.getByText("#00000017")).toBeTruthy();
	expect(screen.getByText("Куплен со скидкой")).toBeTruthy();
	expect(screen.getByText("200 ₽ от 1000 ₽")).toBeTruthy();
	expect(fetchMock).toHaveBeenCalledWith(`/api/tickets/${ticket.id}/purchase`, expect.objectContaining({ method: "GET" }));
	if (!designed)
	{
		await screen.findByRole("button", { name: "Сохранить PNG" });
		for (const [element] of mocks.render.mock.calls)
		{
			expect(element.textContent).not.toContain(details.buyerEmail);
			expect(element.textContent).not.toContain(details.bankOrderId);
			expect(element.textContent).not.toContain("Куплен со скидкой");
		}
	}
	view.rerender(form(null));
	await waitFor(() => expect(screen.queryByText(details.buyerEmail)).toBeNull());
});

test("purchase access is rechecked on reopen, not on focus or reconnect", async () =>
{
	const fetchMock = vi.fn()
		.mockResolvedValueOnce(new Response(JSON.stringify({ buyerEmail: "buyer@example.org", orderNumber: "00000017", finalPrice: 100 })))
		.mockResolvedValueOnce(new Response(JSON.stringify({ msg: "Доступ запрещён" }), { status: 403 }));
	vi.stubGlobal("fetch", fetchMock);
	const { client, view, form } = setup(null);
	client.setQueryData(["user"], { auth: true, id: 1, roles: ["manager"], operations: ["page_events"] });
	const paid = { ...ticket, onlinePurchase: true };
	view.rerender(form(paid));
	expect(await screen.findByText("buyer@example.org")).toBeTruthy();
	await act(async () => { focusManager.setFocused(false); focusManager.setFocused(true); });
	await act(async () => { onlineManager.setOnline(false); onlineManager.setOnline(true); });
	expect(fetchMock).toHaveBeenCalledOnce();
	expect(screen.getByText("buyer@example.org")).toBeTruthy();

	view.rerender(form(null));
	view.rerender(form(paid));
	expect(await screen.findByText("Доступ запрещён")).toBeTruthy();
	expect(screen.queryByText("buyer@example.org")).toBeNull();
	expect(fetchMock).toHaveBeenCalledTimes(2);
});

test("purchase failure keeps the ticket and its QR usable", async () =>
{
	vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({ msg: "Сведения о покупке недоступны", code: "purchase_data_unavailable" }), { status: 409 })));
	const { client, view, form } = setup(null);
	await act(async () => { client.setQueryData(["user"], { auth: true, operations: ["page_events"] }); });
	view.rerender(form({ ...ticket, onlinePurchase: true }));
	expect(await screen.findByText("Сведения о покупке недоступны")).toBeTruthy();
	expect(await screen.findByRole("button", { name: "Сохранить PNG" })).toBeTruthy();
	expect(screen.getByText("Посетитель: Гость")).toBeTruthy();
});

test("a historical promo string alone does not mark an online ticket as discounted", async () =>
{
	const details = { orderNumber: "00000017", buyerEmail: "buyer@example.org", bankOrderId: "BANK-1", bankPosition: 1, basePrice: 1000, discountAmount: 0, finalPrice: 1000, promoCode: null };
	vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify(details))));
	const { client, view, form } = setup(null);
	await act(async () => { client.setQueryData(["user"], { auth: true, operations: ["page_events"] }); });
	view.rerender(form({ ...ticket, onlinePurchase: true, promocode: "LEGACY" }));
	await screen.findByText(details.buyerEmail);
	expect(screen.queryByText("Куплен со скидкой")).toBeNull();
});

test("archived ticket types use the standard QR preview without requesting an archived design", async () =>
{
	const fetchMock = vi.fn();
	vi.stubGlobal("fetch", fetchMock);
	const { view, form } = setup(null);
	view.rerender(form({ ...ticket, typeDeleted: true }));
	expect(await screen.findByRole("button", { name: "Сохранить PNG" })).toBeTruthy();
	expect(mocks.viewer).not.toHaveBeenCalled();
	expect(fetchMock).not.toHaveBeenCalled();
});

test("a missing ticket design falls back to a standard QR preview", async () =>
{
	vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({ msg: "Не найдено" }), { status: 404 })));
	setup(undefined);
	expect(await screen.findByRole("button", { name: "Сохранить PNG" })).toBeTruthy();
	expect(mocks.viewer).not.toHaveBeenCalled();
});

test("the designed preview has no redundant manual switch to a standard ticket", async () =>
{
	const { client, view, form } = setup(null);
	await act(async () => { client.setQueryData(["ticket_type", "10"], ticketTypeFixture({ id: 10, imageId: 42, pattern: { width: 500, height: 300, objects: [] } })); });
	view.rerender(form({ ...ticket, id: 2, typeId: 10, code: "DESIGN-2" }));
	expect(await screen.findByText("Макет DESIGN-2")).toBeTruthy();
	expect(screen.queryByRole("button", { name: "Показать билет с QR-кодом" })).toBeNull();
});
