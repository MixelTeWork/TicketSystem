import { randomUUID } from "node:crypto";
import { test, expect } from "@playwright/test";
import { apiResponse, beginLogout, expectEmptyRequest, expectJsonRequest, login, monitorPage, openEvent, readFixture } from "./browser_helpers.mjs";

const monitors = new WeakMap();

test.beforeEach(async ({ page }) =>
{
	monitors.set(page, monitorPage(page));
});

test.afterEach(async ({ page }, testInfo) =>
{
	await monitors.get(page).finish(testInfo);
});

test("E1 smoke: sign in, load real event data, sign out with an empty POST", async ({ page }) =>
{
	const fixture = readFixture();
	await login(page, fixture, "admin");
	await expect(page.getByText("Тестовая среда", { exact: true })).toBeHidden();
	const requests = monitors.get(page).requests;
	const signedIn = requests.findIndex(request => request.method === "POST" && request.path === "/api/auth");
	expect(signedIn).toBeGreaterThanOrEqual(0);
	expect(requests.slice(signedIn).filter(request => request.path === "/api/user")).toHaveLength(0);
	const beforeFocus = requests.length;
	await page.evaluate(() =>
	{
		window.dispatchEvent(new Event("focus"));
		document.dispatchEvent(new Event("visibilitychange", { bubbles: true }));
	});
	const loaded = apiResponse(page, "POST", "/api/batch");
	await openEvent(page, fixture);
	const batch = await loaded;
	expectJsonRequest(batch.request());
	const paths = batch.request().postDataJSON().requests;
	expect(paths).toEqual(expect.arrayContaining([
		`/api/events/${fixture.event.id}/ticket_types`,
		`/api/events/${fixture.event.id}/tickets_stats`,
	]));
	expect((await batch.json()).responses.map(item => item.status)).toEqual(paths.map(() => 200));
	expect(paths).not.toContain("/api/help/notices");
	expect(requests.slice(beforeFocus).filter(request => ["/api/user", "/api/help/notices"].includes(request.path))).toHaveLength(0);
	for (const type of fixture.types)
		await expect(page.getByRole("cell", { name: `${type.name} Онлайн-продажа разрешена`, exact: true })).toBeVisible();
	await page.getByRole("link", { name: "Список билетов", exact: true }).click();
	await expect(page.getByRole("heading", { name: `Билеты · ${fixture.event.name}`, exact: true })).toBeVisible();
	await expect(page.locator("thead th").filter({ hasText: /^Посетитель$/ })).toBeVisible();
	const otherTab = await page.context().newPage();
	await otherTab.goto(`${fixture.adminUrl}/profile`);
	await expect(otherTab.getByRole("heading", { name: "Профиль", exact: true })).toBeVisible();
	await page.bringToFront();
	await page.locator("header details summary").click();
	beginLogout(page);
	const logout = apiResponse(page, "POST", "/api/logout");
	await page.getByRole("button", { name: "Выйти", exact: true }).click();
	const response = await logout;
	expect(response.status()).toBe(200);
	expectEmptyRequest(response.request());
	await expect(page.getByRole("heading", { name: "Вход в систему", exact: true })).toBeVisible();
	await expect(otherTab.getByRole("heading", { name: "Вход в систему", exact: true })).toBeVisible();
	await otherTab.close();
	await page.goto(`${fixture.adminUrl}/events/${fixture.event.id}`);
	await expect(page).toHaveURL(`${fixture.adminUrl}/auth`);
	await expect(page.getByRole("heading", { name: "Вход в систему", exact: true })).toBeVisible();
	const gets = monitors.get(page).requests.filter(request => request.method === "GET" && request.path.startsWith("/api/"));
	expect(gets.some(request => request.path === "/api/user")).toBe(true);
	for (const request of gets)
	{
		expect(request.hasBody, request.path).toBe(false);
		expect(request.contentType, request.path).toBeNull();
	}
});

test("E1: direct event entry batches notices, keeps promo codes visible and waits for editors", async ({ page }) =>
{
	const fixture = readFixture();
	await login(page, fixture);
	const requests = monitors.get(page).requests;
	const start = requests.length;
	const base = `/api/events/${fixture.event.id}`;
	const first = apiResponse(page, "POST", "/api/batch");
	const promos = apiResponse(page, "GET", base + "/promo_codes");
	await page.goto(`${fixture.adminUrl}/events/${fixture.event.id}`);
	const batch = await first;
	const paths = batch.request().postDataJSON().requests;
	expect(paths.sort()).toEqual([base, base + "/staff", base + "/ticket_types", base + "/tickets_stats", "/api/help/notices"].sort());
	expect((await batch.json()).responses.map(item => item.status)).toEqual(paths.map(() => 200));
	expect((await promos).status()).toBe(200);
	await expect(page.getByRole("button", { name: "Обновить промокоды" })).toBeVisible();
	const reads = requests.slice(start).map(request => request.path).filter(path => path.startsWith("/api/"));
	expect(reads).toEqual(["/api/user", "/api/batch", base + "/promo_codes"]);
	const catalog = apiResponse(page, "GET", base + "/ticket_categories");
	await page.getByRole("button", { name: "Редактировать", exact: true }).last().click();
	expect((await catalog).status()).toBe(200);
});

test("E1: the same admin build identifies the test environment on sign-in and after navigation", async ({ page }) =>
{
	const fixture = readFixture();
	await page.setExtraHTTPHeaders({ "X-E2E-Stage": "1" });
	await login(page, fixture, "admin");
	const badge = page.getByText("Тестовая среда", { exact: true });
	await expect(badge).toBeVisible();
	await openEvent(page, fixture);
	await expect(badge).toBeVisible();
	await page.goto(`${fixture.adminUrl}/profile`);
	await expect(page.getByRole("heading", { name: "Профиль", exact: true })).toBeVisible();
	for (const width of [1280, 320])
	{
		await page.setViewportSize({ width, height: 720 });
		await expect(badge).toBeInViewport();
		expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
	}
	await page.emulateMedia({ media: "print" });
	await expect(badge).toBeHidden();
	await page.emulateMedia({ media: "screen" });
	await page.locator("header details summary").click();
	beginLogout(page);
	await page.getByRole("button", { name: "Выйти", exact: true }).click();
	await expect(page.getByRole("heading", { name: "Вход в систему", exact: true })).toBeVisible();
	await page.reload();
	await expect(page.getByRole("heading", { name: "Вход в систему", exact: true })).toBeVisible();
	await expect(badge).toBeInViewport();
	await page.setExtraHTTPHeaders({});
	await page.reload();
	await expect(page.getByRole("heading", { name: "Вход в систему", exact: true })).toBeVisible();
	await expect(badge).toBeHidden();
});

test("E1: session refresh failure keeps the page in place on desktop and mobile", async ({ page }) =>
{
	const fixture = readFixture();
	await login(page, fixture, "admin");
	await page.goto(`${fixture.adminUrl}/profile`);
	await expect(page.getByRole("heading", { name: "Профиль", exact: true })).toBeVisible();
	const retry = page.getByRole("button", { name: "Проверить снова" });
	const geometry = () => page.locator("main").evaluate(main =>
	{
		const { x, width } = main.getBoundingClientRect();
		return { x, width, overflow: document.documentElement.scrollWidth > window.innerWidth };
	});
	for (const width of [1280, 360])
	{
		await page.setViewportSize({ width, height: 800 });
		const before = await geometry();
		expect(before.overflow).toBe(false);
		await page.getByRole("link", { name: "Билетная система — на главную" }).click();
		await expect(page.getByRole("heading", { name: "Мероприятия", exact: true })).toBeVisible();
		// Navigation after a minute revalidates the session even when returning to the tab does not.
		await page.clock.setFixedTime(new Date(await page.evaluate(() => Date.now() + 61_000)));
		// TanStack Query makes a second attempt after a transient server error.
		for (let attempt = 0; attempt < 2; attempt++)
			monitors.get(page).expectHttpFailure({ origin: fixture.adminUrl, method: "GET", path: "/api/user", status: 503 });
		await page.setExtraHTTPHeaders({ "X-E2E-Session-Outage": "1" });
		await page.locator("header details summary").click();
		await page.getByRole("link", { name: "Профиль", exact: true }).click();
		await expect(page.getByRole("heading", { name: "Профиль", exact: true })).toBeVisible();
		await expect(retry).toBeVisible();
		expect(await geometry()).toEqual(before);
		await page.setExtraHTTPHeaders({});
		await retry.click();
		await expect(retry).toBeHidden();
		expect(await geometry()).toEqual(before);
	}
});

for (const [path, endpoint, success] of [
	["", "/api/check_ticket", "Вход разрешён"],
	["/merch", "/api/issue_merch", "Мерч выдан"],
])
{
	test(`E1: scanner restores the saved result after losing the response to ${endpoint}`, async ({ page }) =>
	{
		const fixture = readFixture();
		await login(page, fixture, "admin");
		await page.addInitScript(endpoint =>
		{
			const send = window.fetch;
			let drop = true;
			window.fetch = async (...args) =>
			{
				const response = await send(...args);
				if (drop && new URL(response.url).pathname === endpoint && response.ok)
				{
					drop = false;
					throw new TypeError("Connection lost after commit");
				}
				return response;
			};
		}, endpoint);
		const scans = [];
		page.on("request", req =>
		{
			if (new URL(req.url()).pathname === endpoint) scans.push(req.postDataJSON());
		});
		await page.goto(`${fixture.adminUrl}/scanner/${fixture.scanner.id}${path}`);
		await page.getByRole("button", { name: "Начать сканирование" }).click();
		await page.getByRole("button", { name: /^(Ручной ввод|Ввести код вручную)$/ }).last().click();
		await page.getByLabel("Код билета", { exact: true }).fill(fixture.scanner.code);
		await page.getByRole("button", { name: "Проверить", exact: true }).click();
		await expect(page.getByText(/Результат проверки неизвестен/)).toBeVisible();
		await page.getByRole("button", { name: "Повторить запрос" }).click();
		await expect(page.getByRole("heading", { name: success, exact: true })).toBeVisible();
		expect(scans).toHaveLength(2);
		expect(scans[0].requestId).toBeTruthy();
		expect(scans[1]).toEqual(scans[0]);
	});
}

test("E1: manually issue, view, edit and delete a ticket through the browser", async ({ page }) =>
{
	const fixture = readFixture();
	const suffix = randomUUID().slice(0, 8);
	const visitor = `Лёша (Alex_7) ${suffix}`;
	const editedVisitor = `Лёша Ёлкин ${suffix}`;
	await login(page, fixture);
	await openEvent(page, fixture);
	await page.getByRole("button", { name: "＋ Добавить билет", exact: true }).click();
	const create = page.getByRole("dialog", { name: "Добавление билета", exact: true });
	await create.getByLabel("Тип билета", { exact: true }).selectOption(String(fixture.types[0].id));
	await create.getByLabel("Посетитель", { exact: true }).fill(visitor);
	await create.getByLabel("Ссылка на посетителя", { exact: true }).fill("https://example.test/visitor");
	await create.getByLabel("Промокод", { exact: true }).fill("E1-MANUAL");
	const price = create.getByLabel("Цена (в рублях)", { exact: true });
	await price.fill("1 50");
	expect(await price.evaluate(input => input.checkValidity())).toBe(false);
	await price.fill("1 500");
	await expect(price).toHaveValue("1500");
	await price.fill("42");
	const created = apiResponse(page, "POST", "/api/tickets");
	await create.getByRole("button", { name: "Создать", exact: true }).click();
	const createdResponse = await created;
	expect(createdResponse.status()).toBe(200);
	expectJsonRequest(createdResponse.request());
	const ticket = await createdResponse.json();
	expect(ticket.personName).toBe(visitor);
	expect(ticket.price).toBe(42);
	expect(ticket.onlinePurchase).toBe(false);
	const view = page.getByRole("dialog", { name: "Просмотр билета", exact: true });
	await expect(view).toBeVisible();
	await expect(view.getByRole("button", { name: "Сохранить PNG", exact: true })).toBeEnabled();
	await view.getByRole("button", { name: "Закрыть", exact: true }).click();
	await page.getByRole("link", { name: "Список билетов", exact: true }).click();
	const row = page.getByRole("row").filter({ has: page.getByRole("cell", { name: visitor, exact: true }) });
	await expect(row).toBeVisible();
	await expect(row.getByRole("cell", { name: "42 ₽", exact: true })).toBeVisible();
	await row.getByRole("button", { name: `Редактировать билет ${ticket.code}`, exact: true }).click();
	const editor = page.getByRole("dialog", { name: "Редактирование билета", exact: true });
	await editor.getByLabel("Посетитель", { exact: true }).fill(editedVisitor);
	await editor.getByLabel("Цена (в рублях)", { exact: true }).fill("43");
	const changed = apiResponse(page, "POST", `/api/tickets/${ticket.id}`);
	await editor.getByRole("button", { name: "Подтвердить", exact: true }).click();
	const changedResponse = await changed;
	expect(changedResponse.status()).toBe(200);
	expectJsonRequest(changedResponse.request());
	const changedTicket = await changedResponse.json();
	expect(changedTicket.personName).toBe(editedVisitor);
	expect(changedTicket.price).toBe(43);
	await expect(editor).toBeHidden();
	await expect(view).toBeVisible();
	await view.getByRole("button", { name: "Закрыть", exact: true }).click();
	const changedRow = page.getByRole("row").filter({ has: page.getByRole("cell", { name: editedVisitor, exact: true }) });
	await expect(changedRow.getByRole("cell", { name: "43 ₽", exact: true })).toBeVisible();
	await changedRow.getByRole("button", { name: `Редактировать билет ${ticket.code}`, exact: true }).click();
	await editor.getByRole("button", { name: "Удалить билет", exact: true }).click();
	const confirmation = page.getByRole("dialog", { name: "Удаление билета", exact: true });
	const deleted = apiResponse(page, "DELETE", `/api/tickets/${ticket.id}`);
	await confirmation.getByRole("button", { name: "Подтвердить", exact: true }).click();
	const deletedResponse = await deleted;
	expect(deletedResponse.status()).toBe(200);
	expectEmptyRequest(deletedResponse.request());
	await expect(changedRow).toHaveCount(0);
	await page.reload();
	await expect(page.getByRole("heading", { name: `Билеты · ${fixture.event.name}`, exact: true })).toBeVisible();
	await expect(page.getByRole("row").filter({ has: page.getByRole("cell", { name: editedVisitor, exact: true }) })).toHaveCount(0);
});

for (const kind of ["percent", "fixed"])
	test(`E1: organizer creates and disables a ${kind} promo with its limit and expiry`, async ({ page }) =>
	{
		const fixture = readFixture();
		const code = `E1-${kind.toUpperCase()}-${randomUUID().slice(0, 8)}`;
		const path = `/api/events/${fixture.event.id}/promo_codes`;
		await login(page, fixture);
		await openEvent(page, fixture);
		await expect(page.getByRole("heading", { name: "Промокоды", exact: true })).toBeVisible();
		await page.getByRole("button", { name: "＋ Добавить промокод", exact: true }).click();
		const create = page.getByRole("dialog", { name: "Новый промокод", exact: true });
		await create.getByLabel("Промокод", { exact: true }).fill(code);
		await create.getByRole("combobox", { name: "Вид скидки", exact: true }).selectOption({ label: kind === "percent" ? "Процент" : "Фиксированная сумма" });
		const value = kind === "percent" ? 25 : 123;
		await create.getByLabel(kind === "percent" ? "Скидка, %" : "Скидка, ₽ на каждый билет", { exact: true }).fill(String(value));
		await create.getByLabel("Лимит билетов", { exact: true }).fill("7");
		const year = new Date().getUTCFullYear() + 1;
		if (kind === "fixed") await create.getByLabel("Без ограничения срока", { exact: true }).check();
		else await create.getByLabel("Действует до (МСК)", { exact: true }).fill(`${year}-01-02T12:34:56`);
		const created = apiResponse(page, "POST", path);
		await create.getByRole("button", { name: "Сохранить", exact: true }).click();
		const response = await created;
		expect(response.status()).toBe(200);
		expectJsonRequest(response.request());
		const promo = await response.json();
		expect(promo.code).toBe(code);
		expect(promo.kind).toBe(kind);
		expect(promo.value).toBe(value);
		expect(promo.maxUses).toBe(7);
		if (kind === "fixed") expect(promo.expiresAt).toBeNull();
		else expect(Date.parse(promo.expiresAt)).toBe(Date.UTC(year, 0, 2, 9, 34, 56));
		await expect(create).toBeHidden();
		const row = page.getByRole("row").filter({ has: page.getByRole("cell", { name: code, exact: true }) });
		await expect(row).toBeVisible();
		await row.getByRole("button", { name: `Изменить промокод ${code}`, exact: true }).click();
		const editor = page.getByRole("dialog", { name: "Изменение промокода", exact: true });
		await editor.getByLabel("Лимит билетов", { exact: true }).fill("9");
		await editor.getByLabel("Включён", { exact: true }).uncheck();
		const changed = apiResponse(page, "POST", `${path}/${promo.id}`);
		await editor.getByRole("button", { name: "Сохранить", exact: true }).click();
		const updated = await changed;
		expect(updated.status()).toBe(200);
		expect(updated.request().postDataJSON().version).toBe(promo.version);
		const updatedPromo = await updated.json();
		expect(updatedPromo.maxUses).toBe(9);
		expect(updatedPromo.enabled).toBe(false);
		expect(updatedPromo.version).toBeGreaterThan(promo.version);
		await expect(editor).toBeHidden();
		await expect(row.getByRole("cell", { name: "Отключён", exact: true })).toBeVisible();
	});

test("E1: clerk sees the event but no promo controls and cannot read them from the API", async ({ page }) =>
{
	const fixture = readFixture();
	await login(page, fixture, "basic");
	await openEvent(page, fixture);
	await expect(page.getByRole("heading", { name: "Промокоды", exact: true })).toHaveCount(0);
	await expect(page.getByRole("button", { name: "＋ Добавить промокод", exact: true })).toHaveCount(0);
	// This explicit read probe shares the real browser cookie; the expected 403 is
	// asserted here and is not hidden by a global browser error allowlist.
	const forbidden = await page.request.get(`${fixture.adminUrl}/api/events/${fixture.event.id}/promo_codes`);
	expect(forbidden.status()).toBe(403);
	await page.goto(`${fixture.adminUrl}/fonts`);
	await expect(page.getByText(/У вас недостат.*прав на просмотр этой страницы/)).toBeVisible();
	await expect(page.getByRole("button", { name: "＋ Добавить", exact: true })).toHaveCount(0);
	const editorRequests = monitors.get(page).requests.filter(request => request.origin === fixture.adminUrl
		&& request.method === "GET" && request.path === `/api/events/${fixture.event.id}/ticket_categories`);
	expect(editorRequests, "Clerk navigation must not start the editor-only query, even if it is later aborted").toHaveLength(0);
});

test("E1: upload and load a real TTF through multipart with the browser CSRF cookie", async ({ page }) =>
{
	const fixture = readFixture();
	const fontName = `E1 PT Sans ${randomUUID().slice(0, 8)}`;
	await login(page, fixture);
	await page.getByRole("link", { name: "Шрифты", exact: true }).click();
	await expect(page.getByRole("heading", { name: "Шрифты", exact: true })).toBeVisible();
	await page.getByRole("button", { name: "＋ Добавить", exact: true }).click();
	const popup = page.getByRole("dialog", { name: "Добавление шрифта", exact: true });
	await popup.getByLabel("Файл", { exact: true }).setInputFiles(fixture.fontPath ?? "/fixtures/PTSans-Regular.ttf");
	await popup.getByLabel("Название", { exact: true }).fill(fontName);
	const created = apiResponse(page, "POST", "/api/fonts");
	await popup.getByRole("button", { name: "Создать", exact: true }).click();
	const response = await created;
	expect(response.status()).toBe(200);
	expect(response.request().headers()["content-type"]).toMatch(/^multipart\/form-data; boundary=/);
	expect(response.request().headers()["x-csrf-token"]).toBeTruthy();
	const font = await response.json();
	expect(font.name).toBe(fontName);
	expect(font.type).toBe("ttf");
	await expect(popup).toBeHidden();
	const row = page.getByRole("row").filter({ hasText: fontName });
	await expect(row).toBeVisible();
	const family = await row.getByRole("cell").nth(1).evaluate(cell => getComputedStyle(cell).fontFamily.replace(/^"|"$/g, ""));
	expect(family).toBe(`font_${font.id}`);
	await expect.poll(() => page.evaluate(expected => [...document.fonts].some(face =>
		(face.family === expected || face.family === JSON.stringify(expected)) && face.status === "loaded"), family)).toBe(true);
	const loadedFaces = await page.evaluate(async expected =>
	{
		const faces = await document.fonts.load(`22px ${JSON.stringify(expected)}`);
		return faces.map(face => ({ family: face.family, status: face.status }));
	}, family);
	expect(loadedFaces.length, "Loading the uploaded family must resolve actual FontFace objects").toBeGreaterThan(0);
	for (const face of loadedFaces)
	{
		expect([family, JSON.stringify(family)]).toContain(face.family);
		expect(face.status).toBe("loaded");
	}
	await expect.poll(() => monitors.get(page).responses.some(item => item.path === `/api/fonts/${font.id}` && item.status === 200)).toBe(true);
});

test("E1: save an uploaded background with missing elements and view server PNG warnings in a popup", async ({ page }) =>
{
	const fixture = readFixture();
	const type = fixture.designType;
	if (!type) throw new Error("Seed an offline designType so this test cannot alter online ticket designs");
	await login(page, fixture);
	await openEvent(page, fixture);
	const row = page.getByRole("row").filter({ has: page.getByRole("cell", { name: type.name, exact: true }).and(page.locator("td")) });
	await row.getByRole("button", { name: /^(Создать|Изменить)$/ }).click();
	const editor = page.getByRole("dialog", { name: "Редактор билета", exact: true });
	await expect(editor).toBeVisible();
	const imagePicker = editor.getByLabel("Изображение макета", { exact: true });
	if (!await imagePicker.isVisible())
		await editor.getByRole("button", { name: "Изменить картинку", exact: true }).click();
	await imagePicker.setInputFiles(fixture.backgroundPath ?? "/fixtures/background.png");
	await expect(editor.getByRole("button", { name: "Изменить картинку", exact: true })).toBeVisible();
	const saved = apiResponse(page, "POST", `/api/ticket_types/${type.id}`);
	const previewed = apiResponse(page, "GET", `/api/ticket_types/${type.id}/preview`);
	await editor.getByRole("button", { name: "Сохранить", exact: true }).click();
	const saveResponse = await saved;
	expect(saveResponse.status()).toBe(200);
	expectJsonRequest(saveResponse.request());
	const previewResponse = await previewed;
	expect(previewResponse.status()).toBe(200);
	expectEmptyRequest(previewResponse.request(), { csrf: false });
	const preview = await previewResponse.json();
	expect(preview.image).toMatch(/^data:image\/png;base64,/);
	expect(preview.warnings.length).toBeGreaterThan(0);
	const popup = page.getByRole("dialog", { name: "Проверочный билет", exact: true });
	await expect(popup).toBeVisible();
	await expect(popup.getByRole("alert")).toContainText("Обратите внимание на оформление билета");
	const image = popup.getByRole("img", { name: "Проверочный билет сохранённого макета", exact: true });
	await expect(image).toBeVisible();
	await expect.poll(() => image.evaluate(element => element.complete && element.naturalWidth > 0)).toBe(true);
	await popup.getByRole("button", { name: "Вернуться к редактированию", exact: true }).click();
	await expect(popup).toBeHidden();
	await expect(editor).toBeVisible();
	await editor.getByRole("button", { name: "Отмена", exact: true }).click();
	await expect(editor).toBeHidden();
});
