import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { StrictMode } from "react";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { ticketTypeFixture } from "../../test/fixtures";
import TicketTypeEditor from "./index";
import { TicketEditor } from "./editor";
import type { UpdateTicketTypeData } from "../../api/ticketTypes";

const clients: QueryClient[] = [];
const originalFonts = Object.getOwnPropertyDescriptor(document, "fonts");
afterEach(() =>
{
	cleanup();
	clients.splice(0).forEach(client => client.clear());
	vi.unstubAllGlobals();
	vi.restoreAllMocks();
	if (originalFonts) Object.defineProperty(document, "fonts", originalFonts);
	else Reflect.deleteProperty(document, "fonts");
});

function setup(qrError = false, strict = false)
{
	vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null);
	vi.stubGlobal("FontFace", vi.fn(function () { return { load: () => Promise.resolve() }; }));
	Object.defineProperty(document, "fonts", { value: { add: vi.fn(), delete: vi.fn() }, configurable: true });
	const qr = vi.spyOn(TicketEditor, "renderQRCode");
	if (qrError) qr.mockRejectedValue(new Error("QR failed"));
	else qr.mockImplementation(() => new Promise(() => {}));
	const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false }, mutations: { retry: false } } });
	clients.push(client);
	client.setQueryData(["fonts"], []);
	client.setQueryData(["ticket_type", "9"], ticketTypeFixture({ id: 9, name: "Type" }));
	const close = vi.fn();
	const form = (open = true, typeId = 9) =>
	{
		const content = <QueryClientProvider client={client}><TicketTypeEditor typeId={typeId} eventId={7} open={open} close={close} /></QueryClientProvider>;
		return strict ? <StrictMode>{content}</StrictMode> : content;
	};
	const view = render(form());
	return { close, client, view, form };
}

const data: UpdateTicketTypeData = { img: null, pattern: { width: 111, height: 222, objects: [] } };

function tryClosing()
{
	for (const name of ["Закрыть", "Отмена"])
	{
		const button = screen.getByRole("button", { name });
		expect((button as HTMLButtonElement).disabled).toBe(true);
		fireEvent.click(button);
	}
	fireEvent.keyDown(document, { key: "Escape" });
}

test("closing and repeated saves are blocked throughout preparation and sending", async () =>
{
	let finishPreparation!: (value: UpdateTicketTypeData) => void;
	let finishRequest!: (value: Response) => void;
	const getData = vi.spyOn(TicketEditor.prototype, "getData").mockImplementation(() => new Promise(resolve => { finishPreparation = resolve; }));
	const fetchMock = vi.fn((url: RequestInfo | URL) => String(url).endsWith("/preview")
		? Promise.resolve(new Response(JSON.stringify({ image: "data:image/png;base64,PREVIEW", warnings: ["Проверьте контраст QR-кода"] })))
		: new Promise<Response>(resolve => { finishRequest = resolve; }));
	vi.stubGlobal("fetch", fetchMock);
	const { close } = setup();
	const save = screen.getByRole("button", { name: "Сохранить" });
	fireEvent.click(save);
	tryClosing();
	fireEvent.click(save);
	expect(getData).toHaveBeenCalledOnce();
	expect(fetchMock).not.toHaveBeenCalled();
	expect(close).not.toHaveBeenCalled();
	await act(async () => { finishPreparation(data); });
	await waitFor(() => expect(fetchMock).toHaveBeenCalledOnce());
	expect(fetchMock.mock.calls[0][0]).toBe("/api/ticket_types/9");
	tryClosing();
	fireEvent.click(save);
	expect(close).not.toHaveBeenCalled();
	expect(fetchMock).toHaveBeenCalledOnce();
	await act(async () => { finishRequest(new Response(JSON.stringify(ticketTypeFixture({ id: 9, name: "Type" })))); });
	expect(await screen.findByAltText("Проверочный билет сохранённого макета")).toBeTruthy();
	const preview = screen.getByRole("dialog", { name: "Проверочный билет" });
	expect(within(preview).getByRole("alert").textContent).toContain("Проверьте контраст QR-кода");
	expect(within(preview).getByAltText("Проверочный билет сохранённого макета")).toBeTruthy();
	expect(within(screen.getByRole("dialog", { name: "Редактор билета" })).queryByRole("img")).toBeNull();
	fireEvent.keyDown(document, { key: "Escape" });
	expect(screen.queryByRole("dialog", { name: "Проверочный билет" })).toBeNull();
	expect(close).not.toHaveBeenCalled();
	fireEvent.click(screen.getByRole("button", { name: "Отмена" }));
	expect(close).toHaveBeenCalledOnce();
});

test("closing the preview while loading cancels it and ignores a late response", async () =>
{
	let finishPreview!: (response: Response) => void;
	let signal: AbortSignal | null | undefined;
	vi.spyOn(TicketEditor.prototype, "getData").mockResolvedValue(data);
	vi.stubGlobal("fetch", vi.fn((url: RequestInfo | URL, options?: RequestInit) =>
	{
		if (!String(url).endsWith("/preview")) return Promise.resolve(new Response(JSON.stringify(ticketTypeFixture({ id: 9 }))));
		signal = options?.signal;
		return new Promise<Response>(resolve => { finishPreview = resolve; });
	}));
	const { close } = setup();
	fireEvent.click(screen.getByRole("button", { name: "Сохранить" }));
	await screen.findByText("Готовим проверочный билет…");
	fireEvent.click(screen.getByRole("button", { name: "Вернуться к редактированию" }));
	expect(signal?.aborted).toBe(true);
	await act(async () => { finishPreview(new Response(JSON.stringify({ image: "data:image/png;base64,LATE", warnings: [] }))); });
	expect(screen.queryByRole("dialog", { name: "Проверочный билет" })).toBeNull();
	expect(close).not.toHaveBeenCalled();
});

test.each(["preparation", "request"])("a %s failure unlocks closing and allows retry", async stage =>
{
	const getData = vi.spyOn(TicketEditor.prototype, "getData").mockResolvedValue(data);
	if (stage == "preparation") getData.mockRejectedValueOnce(new Error("File error"));
	vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("Network error")));
	const { close } = setup();
	fireEvent.click(screen.getByRole("button", { name: "Сохранить" }));
	await waitFor(() => expect(screen.getByRole("alert")).toBeTruthy());
	expect((screen.getByRole("button", { name: "Сохранить" }) as HTMLButtonElement).disabled).toBe(false);
	expect((screen.getByRole("button", { name: "Закрыть" }) as HTMLButtonElement).disabled).toBe(false);
	fireEvent.click(screen.getByRole("button", { name: "Сохранить" }));
	await waitFor(() => expect(getData).toHaveBeenCalledTimes(2));
	await waitFor(() => expect((screen.getByRole("button", { name: "Отмена" }) as HTMLButtonElement).disabled).toBe(false));
	fireEvent.keyDown(document, { key: "Escape" });
	expect(close).toHaveBeenCalledOnce();
});

test("background cache updates preserve the draft until reopening or changing the ticket type", async () =>
{
	const setData = vi.spyOn(TicketEditor.prototype, "setData");
	const { client, view, form } = setup();
	expect(setData).toHaveBeenCalledOnce();
	const editor = setData.mock.contexts[0];
	if (!(editor instanceof TicketEditor)) throw new Error("Editor was not initialized");
	const draft = await editor.getData("draft", 7);
	const updated = ticketTypeFixture({ id: 9, name: "Updated", pattern: { ...data.pattern, width: 333 } });
	await act(async () => { client.setQueryData(["ticket_type", "9"], updated); });
	expect(setData).toHaveBeenCalledOnce();
	expect((await editor.getData("draft", 7)).pattern).toEqual(draft.pattern);
	view.rerender(form(false));
	view.rerender(form());
	expect((await editor.getData("draft", 7)).pattern.width).toBe(333);
	client.setQueryData(["ticket_type", "10"], { ...updated, id: 10, pattern: { ...data.pattern, width: 444 } });
	view.rerender(form(true, 10));
	expect((await editor.getData("draft", 7)).pattern.width).toBe(444);
});

test.each([200, 503])("a deferred type B response (%s) cannot save the previous type's draft or a default layout", async status =>
{
	let finish!: (response: Response) => void;
	const getData = vi.spyOn(TicketEditor.prototype, "getData");
	const typeB = ticketTypeFixture({ id: 10, name: "Type B", pattern: { width: 333, height: 444, objects: [] } });
	const fetchMock = vi.fn((url: RequestInfo | URL, options?: RequestInit) =>
	{
		if (options?.method == "POST") return Promise.resolve(new Response(JSON.stringify(typeB)));
		if (String(url).endsWith("/preview")) return Promise.resolve(new Response(JSON.stringify({ image: null, warnings: [] })));
		return new Promise<Response>(resolve => { finish = resolve; });
	});
	vi.stubGlobal("fetch", fetchMock);
	const { view, form, close } = setup();
	view.rerender(form(true, 10));
	await waitFor(() => expect(fetchMock).toHaveBeenCalledOnce());
	expect(screen.getByRole("button", { name: "Сохранить" })).toHaveProperty("disabled", true);
	fireEvent.click(screen.getByRole("button", { name: "Сохранить" }));
	expect(getData).not.toHaveBeenCalled();
	await act(async () => { finish(new Response(JSON.stringify(status == 200 ? typeB : { msg: "Не удалось загрузить вид" }), { status })); });
	if (status != 200)
	{
		expect((await screen.findByRole("alert")).textContent).toContain("Не удалось загрузить вид");
		expect(screen.getByRole("button", { name: "Сохранить" })).toHaveProperty("disabled", true);
		fireEvent.click(screen.getByRole("button", { name: "Сохранить" }));
		expect(getData).not.toHaveBeenCalled();
		expect(fetchMock).toHaveBeenCalledOnce();
		return;
	}
	await waitFor(() => expect(screen.getByRole("button", { name: "Сохранить" })).toHaveProperty("disabled", false));
	fireEvent.click(screen.getByRole("button", { name: "Сохранить" }));
	await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(3));
	expect(close).not.toHaveBeenCalled();
	expect(fetchMock.mock.calls[1][0]).toBe("/api/ticket_types/10");
	expect(JSON.parse(String(fetchMock.mock.calls[1][1]?.body)).pattern).toMatchObject({ width: 333, height: 444 });
});

test("QR generation errors are visible in the editor", async () =>
{
	setup(true);
	expect((await screen.findByRole("alert")).textContent).toContain("Не удалось создать QR-код билета");
});

test("StrictMode restores editor resources after effect cleanup", async () =>
{
	const setData = vi.spyOn(TicketEditor.prototype, "setData");
	setup(false, true);
	expect(setData).toHaveBeenCalledTimes(2);
	const editor = setData.mock.contexts[1];
	if (!(editor instanceof TicketEditor)) throw new Error("Editor was not initialized");
	expect((await editor.getData("draft", 7)).pattern.objects).toHaveLength(5);
	expect(TicketEditor.renderQRCode).toHaveBeenCalledTimes(2);
});

test("selected background size gives a hint at 1.5 MB and a warning at 4 MB without blocking save", () =>
{
	vi.stubGlobal("URL", { createObjectURL: vi.fn(() => "blob:background"), revokeObjectURL: vi.fn() });
	const { view, form } = setup();
	const choose = (bytes: number) =>
	{
		const change = screen.queryByRole("button", { name: "Изменить картинку" });
		if (change) fireEvent.click(change);
		const file = new File([], "background.png", { type: "image/png" });
		Object.defineProperty(file, "size", { value: bytes });
		fireEvent.change(screen.getByLabelText("Изображение макета"), { target: { files: [file] } });
	};
	choose(1_500_000);
	expect(screen.getByRole("status").textContent).toContain("1,5 МБ");
	expect(screen.queryByRole("alert")).toBeNull();
	choose(4_000_000);
	expect(screen.getByRole("alert").textContent).toContain("4 МБ");
	expect((screen.getByRole("button", { name: "Сохранить" }) as HTMLButtonElement).disabled).toBe(false);
	choose(1_499_999);
	expect(screen.queryByRole("status")).toBeNull();
	expect(screen.queryByRole("alert")).toBeNull();
	choose(10_500_000);
	expect(screen.getByRole("alert").textContent).toContain("10,5 МБ");
	view.rerender(form(false));
	view.rerender(form());
	expect(screen.queryByRole("alert")).toBeNull();
});
