import { randomUUID } from "node:crypto";
import { test, expect } from "@playwright/test";
import { apiResponse, expectJsonRequest, login, monitorPage, openEvent, readFixture } from "./browser_helpers.mjs";

test.describe.configure({ timeout: 120_000 });
const prefix = "/api/public/sales/v1";
const controlHeaders = { "X-E2E-Control": process.env.E2E_CONTROL_TOKEN ?? "e2e-control-only" };
const audits = new WeakMap();

test.beforeEach(async ({ page, request }) =>
{
	const context = page.context();
	const entries = [monitorPage(page)];
	const onPage = opened => entries.push(monitorPage(opened));
	context.on("page", onPage);
	audits.set(context, { entries, onPage });
	await configureProviders(request);
});

test.afterEach(async ({ page }, testInfo) =>
{
	const { entries, onPage } = audits.get(page.context());
	page.context().off("page", onPage);
	for (const audit of entries) await audit.finish(testInfo);
});

async function privateJson(request, path, data, timeout)
{
	const response = data === undefined
		? await request.get(path, { headers: controlHeaders, ...(timeout === undefined ? {} : { timeout }) })
		: await request.post(path, { headers: controlHeaders, data, timeout: timeout ?? 90_000 });
	expect(response.status(), `Private stand control ${new URL(path).pathname}`).toBe(200);
	return response.json();
}

function providerSnapshot(request)
{
	return privateJson(request, "http://providers:8081/__control");
}

function configureProviders(request, overrides = {})
{
	return privateJson(request, "http://providers:8081/__control", {
		action: "configure", registration: [], smtp: [], statusFailures: 0, callbackEnabled: true, ...overrides,
	});
}

function facts(request, timeout)
{
	return privateJson(request, "http://control:8001/facts", undefined, timeout);
}

function worker(request, rounds = 2, timeout)
{
	return privateJson(request, "http://control:8001/worker", { rounds }, timeout);
}

function orderFact(snapshot, orderRef)
{
	const order = snapshot.orders.find(value => value.reference === orderRef);
	expect(order, "Order exists in the actual MySQL database").toBeDefined();
	return order;
}

async function openShop(page, fixture)
{
	await page.goto(`${fixture.shopUrl}/tickets`);
	await expect(page.getByTestId("sale-ticket-type").first()).toBeVisible();
	const decline = page.getByRole("button", { name: "Отклонить", exact: true });
	if (await decline.isVisible()) await decline.click();
}

function ticketCard(page, type)
{
	return page.locator(`[data-testid="sale-ticket-type"][data-type-id="${type.id}"]`);
}

async function prepareCart(page, fixture, typeIndexes, promoCode = "")
{
	await openShop(page, fixture);
	const suffix = randomUUID().slice(0, 8);
	const email = `e2e-${suffix}@buyer.test`;
	const names = typeIndexes.map((_, index) => `Лёша Ёлкин ${suffix} ${index + 1}`);
	for (const index of typeIndexes)
		await ticketCard(page, fixture.types[index]).getByRole("button", { name: /^(Купить|Добавить) билет$/ }).click();
	await page.getByLabel("Email покупателя", { exact: true }).fill(email);
	await page.getByLabel("Повторите email", { exact: true }).fill(email);
	for (let index = 0; index < names.length; index++)
	{
		const item = page.getByTestId("cart-item").nth(index);
		await item.getByLabel("Имя посетителя", { exact: true }).fill(names[index]);
	}
	await page.getByLabel("Промокод (необязательно)", { exact: true }).fill(promoCode);
	return { email, names, typeIndexes };
}

async function calculate(page, fixture)
{
	const quoted = apiResponse(page, "POST", `${prefix}/${fixture.saleKey}/quotes`);
	await page.getByRole("button", { name: "Рассчитать стоимость", exact: true }).click();
	const response = await quoted;
	expect(response.status()).toBe(200);
	await expect(page.getByTestId("order-quote")).toBeVisible();
	return response.json();
}

async function reserve(page, fixture)
{
	const accepted = apiResponse(page, "POST", `${prefix}/${fixture.saleKey}/orders`);
	await confirmReservation(page);
	const response = await accepted;
	expect(response.status()).toBe(201);
	const order = await response.json();
	await expect(page).toHaveURL(/^https:\/\/shop\.test\/tickets\/result\/?$/);
	await expect(page.getByTestId("order-status")).toBeVisible();
	await assertPrivateLedger(page);
	return order;
}

function purchaseConsent(page)
{
	return page.getByRole("checkbox", { name: /^Я соглашаюсь с правилами мероприятия, условиями публичной оферты и политикой обработки персональных данных/ });
}

async function confirmReservation(page)
{
	await purchaseConsent(page).check();
	await page.getByRole("button", { name: /^Подтвердить заказ на / }).click();
}

async function assertPrivateLedger(page, expectedOrderRef)
{
	const result = await page.evaluate(key =>
	{
		const data = JSON.parse(localStorage.getItem(key));
		const secret = data?.intent?.accessToken;
		return {
			personalData: !!data?.order && Object.keys(data.intent).some(field => field !== "accessToken"),
			stored: typeof secret === "string" && /^[a-f0-9]{64}$/.test(secret),
			inUrl: !!secret && location.href.includes(secret),
			inDom: !!secret && document.documentElement.outerHTML.includes(secret),
			requestId: data?.intent?.requestId,
			paymentRequestId: data?.paymentRequestId,
			orderRef: data?.order?.orderRef,
		};
	}, `indiecon.checkout.v1:${prefix}:${readFixture().saleKey}`);
	expect(result.stored).toBe(true);
	expect(result.personalData).toBe(false);
	expect(result.inUrl).toBe(false);
	expect(result.inDom).toBe(false);
	if (expectedOrderRef) expect(result.orderRef).toBe(expectedOrderRef);
	return { requestId: result.requestId, paymentRequestId: result.paymentRequestId };
}

async function intentFingerprint(page)
{
	// Compare the complete immutable intent without copying its guest secret into diagnostics.
	return page.evaluate(async key =>
	{
		const intent = JSON.parse(localStorage.getItem(key))?.intent;
		const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(JSON.stringify(intent)));
		return Array.from(new Uint8Array(digest), value => value.toString(16).padStart(2, "0")).join("");
	}, `indiecon.checkout.v1:${prefix}:${readFixture().saleKey}`);
}

async function goToBank(page, order, action = "Перейти к оплате")
{
	const payment = apiResponse(page, "POST", `${prefix}/orders/${order.orderRef}/payment`);
	await page.getByRole("button", { name: action, exact: true }).click();
	const response = await payment;
	expect(response.status()).toBe(200);
	await expect(page).toHaveURL(/^https:\/\/bank\.test\/payment\?mdOrder=/);
	await expect(page.getByRole("heading", { name: "Локальная тестовая оплата", exact: true })).toBeVisible();
	return new URL(page.url()).searchParams.get("mdOrder");
}

async function bankAction(page, action = "Оплатить тестовый заказ")
{
	await page.getByRole("button", { name: action, exact: true }).click();
	await expect(page).toHaveURL(/^https:\/\/shop\.test\/tickets\/result\/?$/);
	await expect(page.getByTestId("order-status")).toBeVisible();
}

async function advanceOrder(request, orderRef, phase = "delivered")
{
	if (!["issued", "delivered"].includes(phase)) throw new Error("Unknown order phase");
	const started = performance.now();
	const deadline = started + (phase === "issued" ? 60_000 : 100_000);
	const remaining = () => Math.max(1, Math.ceil(deadline - performance.now()));
	const reports = [];
	let snapshot;
	let order;
	let jobs = [];
	let parts = [];
	const readProgress = async timeout =>
	{
		snapshot = await facts(request, timeout);
		order = orderFact(snapshot, orderRef);
		// Catalog jobs do not reference an order.
		jobs = snapshot.jobs.filter(job => job.referenceId === order.id && job.kind !== "publish_catalog");
		parts = snapshot.parts.filter(part => part.orderId === order.id);
	};
	try
	{
		while (performance.now() < deadline)
		{
			await readProgress(remaining());
			if (order.attentionCode || order.paymentState === "manual_review" || order.fulfillmentState === "manual_review"
				|| order.deliveryState === "failed" || (order.reservationState === "released" && order.fulfillmentState !== "issued")
				|| jobs.some(job => job.state === "failed") || parts.some(part => part.state === "failed"))
				throw new Error(`Order cannot reach ${phase}: a terminal failure requires investigation`);
			if (order.paymentState === "paid" && order.fulfillmentState === "issued"
				&& (phase === "issued" || order.deliveryState === "sent")) return snapshot;
			if (performance.now() >= deadline) break;
			const result = await worker(request, 1, remaining());
			reports.push(...result.reports.map(value => ({ elapsedMs: Math.round(performance.now() - started), ...JSON.parse(value) })));
		}
		throw new Error(`Order did not reach ${phase} before its phase deadline`);
	}
	catch (error)
	{
		try { await readProgress(3_000); }
		catch { /* Keep the previous facts if the real app/control is unavailable at failure. */ }
		let providerProgress = { unavailable: true };
		try
		{
			const provider = await privateJson(request, "http://providers:8081/__control", undefined, 3_000);
			providerProgress = {
				registrationCalls: provider.registrationCalls, statusRequests: provider.statusRequests, statusCalls: provider.statusCalls,
				smtpAttempts: provider.smtpAttempts, callbackAttempts: provider.callbackAttempts, callbackAccepted: provider.callbackAccepted,
				bankStates: provider.orders.map(value => ({ state: value.state, statusCalls: value.statusCalls })),
				messages: provider.messages.map(value => ({ bytes: value.bytes, acknowledged: value.acknowledged })),
			};
		}
		catch { /* Keep the last actual order/job facts when the diagnostic peer is unavailable. */ }
		await test.info().attach(`order-${phase}-progress`, {
			body: JSON.stringify({ phase, orderRef, elapsedMs: Math.round(performance.now() - started), order, jobs, parts, providerProgress, reports }, null, 2),
			contentType: "application/json",
		});
		throw error;
	}
}

async function refreshResult(page, orderRef)
{
	const refreshed = apiResponse(page, "GET", `${prefix}/orders/${orderRef}`);
	await page.getByRole("button", { name: "Обновить статус", exact: true }).click();
	expect((await refreshed).status()).toBe(200);
}

async function deliveredMessages(request, email)
{
	const snapshot = await providerSnapshot(request);
	const messages = snapshot.messages.filter(message => message.to === email);
	return Promise.all(messages.map(message => privateJson(request, `http://providers:8081/__control/messages/${message.id}`)));
}

async function decodePng(page, base64)
{
	if (!await page.evaluate(() => typeof window.QrScanner === "function"))
		await page.addScriptTag({ url: process.env.E2E_QR_SCANNER_URL ?? "https://shop.test/e2e-scanner/qr-scanner.umd.min.js" });
	return page.evaluate(async value =>
	{
		const image = new Image();
		image.src = `data:image/png;base64,${value}`;
		await image.decode();
		const result = await window.QrScanner.scanImage(image, { returnDetailedScanResult: true, alsoTryWithoutScanRegion: true });
		return { code: typeof result === "string" ? result : result.data, width: image.naturalWidth, height: image.naturalHeight };
	}, base64);
}

async function assertDelivery(page, request, cart, tickets)
{
	const messages = await deliveredMessages(request, cart.email);
	expect(messages.length).toBeGreaterThan(0);
	const decoded = [];
	const filenames = [];
	for (const message of messages)
	{
		expect(message.acknowledged).toBe(true);
		expect(message.to).toBe(cart.email);
		expect(message.messageId).toBeTruthy();
		const mime = Buffer.from(message.rawBase64, "base64");
		expect(mime.length).toBe(message.bytes);
		expect(mime.length).toBeLessThanOrEqual(90_000);
		expect(mime.toString("ascii")).toContain("multipart/mixed");
		for (const attachment of message.attachments)
		{
			filenames.push(attachment.filename);
			expect(attachment.contentType).toBe("image/png");
			expect(Buffer.from(attachment.base64, "base64").subarray(0, 8).toString("hex")).toBe("89504e470d0a1a0a");
			const image = await decodePng(page, attachment.base64);
			expect(image.width).toBeGreaterThan(0);
			expect(image.height).toBeGreaterThan(0);
			decoded.push(image.code);
		}
	}
	expect(decoded.sort()).toEqual(tickets.map(ticket => ticket.code).sort());
	expect(filenames).toEqual(tickets.length === 1 ? ["Билет.png"] : cart.names.map((_, index) => `Билет ${index + 1}.png`));
	expect(tickets.map(ticket => ticket.personName).sort()).toEqual([...cart.names].sort());
	return messages;
}

async function saveDisplayedTicket(page, position, personName, filename)
{
	const viewer = page.getByRole("region", { name: "Билеты заказа" });
	const image = viewer.getByRole("img", { name: `Билет ${position} с QR-кодом для ${personName}` });
	await expect(image).toBeVisible();
	await image.evaluate(element => element.decode());
	const link = viewer.getByRole("link", { name: "Скачать билет (PNG)" });
	const src = await image.getAttribute("src");
	expect(src).toMatch(/^blob:/);
	await expect(link).toHaveAttribute("href", src);
	const download = page.waitForEvent("download");
	await link.click();
	const file = await download;
	expect(file.suggestedFilename()).toBe(filename);
	const stream = await file.createReadStream();
	const chunks = [];
	for await (const chunk of stream) chunks.push(chunk);
	const bytes = Buffer.concat(chunks);
	expect(bytes.subarray(0, 8).toString("hex")).toBe("89504e470d0a1a0a");
	return bytes.toString("base64");
}

test("E2: dates share a card and quantities follow edits without dropping visitor names", async ({ page }) =>
{
	const fixture = readFixture();
	await page.setViewportSize({ width: 360, height: 800 });
	await page.addInitScript(() => localStorage.setItem("theme", "dark"));
	await openShop(page, fixture);
	const [standard, both, second] = fixture.types.map(type => ticketCard(page, type));
	const group = page.getByTestId("sale-ticket-category").filter({ has: standard });
	await expect(group.getByTestId("sale-ticket-type")).toHaveCount(3);
	const expectedOrder = [fixture.types[0], fixture.types[2], fixture.types[1]];
	for (const [index, type] of expectedOrder.entries())
		await expect(group.getByTestId("sale-ticket-type").nth(index)).toHaveAttribute("data-type-id", String(type.id));
	await expect(both).toContainText("Все дни");
	await expect(both).not.toContainText(fixture.types[1].name);
	await expect(page.getByTestId("sale-ticket-category")).toHaveCount(2);
	expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
	await expect(page.getByRole("main").getByRole("link", { name: "event.determination@gmail.com", exact: true })).toHaveAttribute("href", "mailto:event.determination@gmail.com");
	await expect(page.getByRole("main")).toContainText("Укажите номер заказа, если он уже оформлен.");
	const buy = standard.getByRole("button", { name: "Купить билет" });
	const add = standard.getByRole("button", { name: "Добавить билет" });
	await buy.press("Enter");
	await expect(add).toBeFocused();
	await standard.getByRole("button", { name: "Убрать билет" }).press("Space");
	await expect(buy).toBeFocused();
	await buy.click();
	await add.click();
	const visitors = page.getByTestId("cart-item");
	await expect(visitors).toHaveCount(2);
	await visitors.last().getByLabel("Имя посетителя").fill("Лёша Ёлкин");
	await standard.getByRole("button", { name: "Убрать билет" }).click();
	await expect(visitors).toHaveCount(1);
	await expect(visitors.getByLabel("Имя посетителя")).toHaveValue("Лёша Ёлкин");
	const select = visitors.getByRole("combobox");
	await expect(select).toHaveCSS("color-scheme", "dark");
	const choices = select.getByRole("option");
	await expect(choices).toHaveCount(3);
	await expect(choices.first()).toHaveCSS("background-color", await select.evaluate(node => getComputedStyle(node).backgroundColor));
	for (const [index, type] of expectedOrder.entries())
		await expect(choices.nth(index)).toHaveAttribute("value", String(type.id));
	await expect(choices.last()).toHaveText("Standard E2E, Все дни");
	await select.selectOption(String(fixture.types[1].id));
	await expect(standard.getByRole("button", { name: "Купить билет" })).toBeVisible();
	await expect(both.getByRole("button", { name: "Убрать билет" })).toBeVisible();
	await second.getByRole("button", { name: "Купить билет" }).click();
	await expect(visitors).toHaveCount(2);
	const summary = page.locator("summary").filter({ hasText: "Ваш заказ" });
	await expect(summary).toContainText("Билетов: 2 из 20");
	await summary.click();
	await expect(page.getByText("Standard E2E, Все дни × 1", { exact: true })).toBeVisible();
	page.once("dialog", dialog => dialog.dismiss());
	await page.getByRole("button", { name: "Очистить", exact: true }).click();
	await expect(visitors).toHaveCount(2);
	await summary.click();
	const remove = both.getByRole("button", { name: "Убрать билет" });
	page.once("dialog", dialog => dialog.dismiss());
	await remove.click();
	await expect(visitors).toHaveCount(2);
	page.once("dialog", dialog => dialog.accept());
	await remove.click();
	await expect(visitors).toHaveCount(1);
	await expect(visitors.getByLabel("Имя посетителя")).toHaveValue("");
	await visitors.getByRole("button", { name: "Удалить билет 1" }).click();
	await expect(second.getByRole("button", { name: "Купить билет" })).toBeVisible();
	await expect(visitors).toHaveCount(0);
	await expect(summary).toHaveCount(0);
	await buy.click();
	const fields = ["Email покупателя", "Повторите email", "Промокод (необязательно)"].map(name => page.getByLabel(name, { exact: true }));
	await fields[0].fill("first@buyer.test");
	await fields[1].fill("first@buyer.test");
	await fields[2].fill("PROMO");
	await summary.click();
	page.once("dialog", dialog => dialog.accept());
	await page.getByRole("button", { name: "Очистить", exact: true }).click();
	await expect(visitors).toHaveCount(0);
	await expect(summary).toHaveCount(0);
	await buy.click();
	for (const field of fields) await expect(field).toHaveValue("");
});

test("E2: sold-out catalog, buyer email and purchase consent use the actual static shop", async ({ page }) =>
{
	const fixture = readFixture();
	await page.addInitScript(() =>
	{
		if (location.origin === "https://shop.test") localStorage.setItem("cookie-consent", "accepted");
	});
	await openShop(page, fixture);
	expect(await page.evaluate(() => localStorage.getItem("cookie-consent"))).toBe("accepted");
	await expect(page.locator('script[src*="mc.yandex.ru"], img[src*="mc.yandex.ru"]')).toHaveCount(0);
	const sold = ticketCard(page, fixture.types[3]);
	await expect(sold).toContainText("Распродано");
	await expect(sold.getByRole("button")).toHaveCount(0);
	await ticketCard(page, fixture.types[0]).getByRole("button", { name: "Купить билет", exact: true }).click();
	for (const name of ["Email покупателя", "Повторите email", "Имя посетителя", "Промокод (необязательно)"])
		await expect(page.getByLabel(name, { exact: true })).toHaveClass(/\bym-disable-keys\b/);
	await page.getByLabel("Email покупателя", { exact: true }).fill("buyer-one@example.test");
	await page.getByLabel("Повторите email", { exact: true }).fill("buyer-two@example.test");
	await page.getByRole("button", { name: "Рассчитать стоимость", exact: true }).click();
	await expect(page.getByLabel("Повторите email", { exact: true })).toBeFocused();
	await page.getByLabel("Имя посетителя", { exact: true }).fill("Лёша Ёлкин");
	await page.getByRole("button", { name: "Рассчитать стоимость", exact: true }).click();
	await expect(page.getByRole("alert")).toContainText("Адреса электронной почты не совпадают");
	await expect(page.getByLabel("Повторите email", { exact: true })).toBeFocused();
	await expect(page.getByTestId("order-quote")).toHaveCount(0);
	const traffic = audits.get(page.context()).entries[0].requests;
	expect(traffic.filter(value => value.path === `${prefix}/${fixture.saleKey}/quotes`)).toHaveLength(0);
	expect(traffic.filter(value => value.origin === "https://mc.yandex.ru")).toHaveLength(0);

	await page.getByLabel("Повторите email", { exact: true }).fill("buyer-one@example.test");
	await page.getByLabel("Промокод (необязательно)", { exact: true }).fill("   ");
	await calculate(page, fixture);
	await expect(page.getByTestId("order-quote")).not.toContainText("промокод", { ignoreCase: true });
	await expect(page.getByTestId("order-quote").locator(".ym-hide-content")).toHaveText("Лёша Ёлкин");
	const consent = purchaseConsent(page);
	const confirm = page.getByRole("button", { name: /^Подтвердить заказ на / });
	await expect(consent).not.toBeChecked();
	await expect(confirm).toBeDisabled();
	for (const [label, path, heading] of [
		["условиями публичной оферты", "/offer", /публичной оферты/i],
		["правилами мероприятия", "/event-rules", /правила мероприятия/i],
		["политикой обработки персональных данных", "/privacy-policy", /обработки персональных данных/i],
	])
	{
		const opened = page.waitForEvent("popup");
		await page.getByTestId("order-quote").getByRole("link", { name: label, exact: true }).click();
		const documentPage = await opened;
		await expect(documentPage).toHaveURL(fixture.shopUrl + path);
		await expect(documentPage.getByRole("heading", { level: 1, name: heading })).toBeVisible();
		await documentPage.close();
		await expect(consent).not.toBeChecked();
	}
	await consent.check();
	await expect(confirm).toBeEnabled();
	await page.getByLabel("Имя посетителя", { exact: true }).fill("Алексей Ёлкин");
	await calculate(page, fixture);
	await expect(consent).not.toBeChecked();
	await expect(confirm).toBeDisabled();
	expect(traffic.filter(value => value.path === `${prefix}/${fixture.saleKey}/orders`)).toHaveLength(0);
});

test("E2: mixed partial promo purchase survives repeated payment navigation and delivers real PNG/QR", async ({ page, request }) =>
{
	const fixture = readFixture();
	const before = await facts(request);
	const beforeProviders = await providerSnapshot(request);
	const cart = await prepareCart(page, fixture, [0, 1, 0], fixture.promos.partial);
	const summary = page.locator("summary").filter({ hasText: "Ваш заказ" });
	await expect(summary.locator("strong")).toHaveText("500 ₽");
	const quote = await calculate(page, fixture);
	expect(quote.total).toBe(420);
	await expect(summary.locator("strong")).toHaveText("420 ₽");
	await summary.click();
	await expect(page.getByText("Standard E2E, Все дни × 1", { exact: true }).locator("..")).toContainText("240 ₽");
	await expect(page.getByText(/Standard E2E, .* × 2/).locator("..")).toContainText("180 ₽");
	await summary.click();
	expect(quote.discountedCount).toBe(2);
	expect(quote.items.map(item => item.discountAmount)).toEqual([20, 60, 0]);
	await expect(page.getByTestId("order-quote")).toContainText(
		"Оставшихся использований промокода не хватило на все билеты, он был применён к 2 из 3 билетов, с максимально возможной выгодой.",
	);
	await expect(page.getByTestId("order-quote").locator("li").nth(0)).toContainText(`· ${cart.names[0]} — 80 ₽`);
	await expect(page.getByTestId("order-quote").locator("li").nth(1)).toContainText(`Standard E2E, Все дни · ${cart.names[1]} — 240 ₽`);
	await expect(page.getByTestId("order-quote").locator("li").nth(2)).not.toContainText("Скидка");
	const order = await reserve(page, fixture);
	const ledger = await assertPrivateLedger(page);
	const bankId = await goToBank(page, order);
	await page.goBack();
	await expect(page.getByTestId("order-status")).toBeVisible();
	await expect(page.locator(".ym-hide-content").getByTestId("order-status")).toBeVisible();
	const refund = page.getByRole("link", { name: "Условия возврата" });
	await expect(refund).toHaveCount(0);
	expect(await assertPrivateLedger(page)).toEqual(ledger);
	expect(await goToBank(page, order, "Продолжить оплату")).toBe(bankId);
	const registered = await providerSnapshot(request);
	expect(registered.registrationCalls).toBe(beforeProviders.registrationCalls + 1);
	const bank = await privateJson(request, `http://providers:8081/__control/orders/${bankId}`);
	expect(bank.amount).toBe(42_000);
	expect(bank.basket.cartItems.items.map(item => item.itemAmount)).toEqual([8_000, 24_000, 10_000]);
	expect(bank.basket.customerDetails.email).toBe(cart.email);
	const checked = apiResponse(page, "POST", `${prefix}/orders/${order.orderRef}/payment-check`);
	await bankAction(page);
	expect(await (await checked).json()).toMatchObject({ paymentState: "paid" });
	await expect(page.getByRole("timer")).toHaveCount(0);
	await expect(page.getByTestId("order-status")).toContainText("Оплата подтверждена");
	await expect(refund).toHaveAttribute("href", "/offer#refund");
	await expect(page.getByText(/Для полного возврата отправьте заявку до .+ включительно/)).toBeVisible();
	await expect(page.locator("main a[href^='mailto:']")).toBeVisible();
	await expect(page.getByRole("button", { name: /оплат[уе]/i })).toHaveCount(0);
	expect((await providerSnapshot(request)).registrationCalls).toBe(registered.registrationCalls);
	await expect(page).toHaveURL(/^https:\/\/shop\.test\/tickets\/result\/?$/);
	const settled = await advanceOrder(request, order.orderRef);
	const observedPayment = await providerSnapshot(request);
	expect(observedPayment.callbackAttempts).toBe(beforeProviders.callbackAttempts + 1);
	expect(observedPayment.callbackAccepted).toBe(beforeProviders.callbackAccepted + 1);
	expect(settled.orders.length).toBe(before.orders.length + 1);
	expect(settled.items).toBe(before.items + 3);
	const previousIds = new Set(before.tickets.map(ticket => ticket.id));
	const tickets = settled.tickets.filter(ticket => !previousIds.has(ticket.id));
	expect(tickets).toHaveLength(3);
	expect(tickets.map(ticket => ticket.price).sort((a, b) => a - b)).toEqual([80, 100, 240]);
	await refreshResult(page, order.orderRef);
	await expect(page.getByTestId("order-status")).toContainText("Билеты отправлены на вашу почту");
	await expect(page.getByRole("main").getByRole("link", { name: "event.determination@gmail.com", exact: true })).toHaveAttribute("href", "mailto:event.determination@gmail.com");
	await expect(page.getByRole("main")).toContainText("Укажите номер заказа и имена на возвращаемых билетах.");
	const messages = await assertDelivery(page, request, cart, tickets);
	const fileRequests = [];
	const observe = req =>
	{
		const url = new URL(req.url());
		if (url.pathname.startsWith("/ticketshop/catalog/tickets/") || url.pathname.startsWith(prefix))
			fileRequests.push({ direct: /^\/ticketshop\/catalog\/tickets\/[a-f0-9]{64}\.png$/.test(url.pathname), auth: !!req.headers().authorization });
	};
	page.on("request", observe);
	await page.setViewportSize({ width: 360, height: 800 });
	await page.getByRole("button", { name: "Показать билеты" }).click();
	const select = page.getByRole("combobox", { name: "Выберите билет" });
	await expect(select.getByRole("option")).toHaveCount(3);
	const attachments = messages.flatMap(message => message.attachments);
	for (const position of [1, 3])
	{
		if (position !== 1) await select.selectOption(String(position));
		const file = await saveDisplayedTicket(page, position, cart.names[position - 1], `Билет ${position}.png`);
		expect(file === attachments[position - 1].base64, "The saved PNG must match the email attachment").toBe(true);
	}
	expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
	await assertPrivateLedger(page, order.orderRef);
	page.off("request", observe);
	expect(fileRequests).toEqual([{ direct: true, auth: false }, { direct: true, auth: false }]);
	expect(await page.evaluate(() => JSON.stringify(localStorage).includes(".png"))).toBe(false);
	await page.getByRole("button", { name: "Скрыть билеты" }).click();
	await expect(page.getByRole("link", { name: "Скачать билет (PNG)" })).toHaveCount(0);
	await page.reload();
	await expect(page.getByTestId("order-status")).toContainText("Билеты отправлены на вашу почту");
	await expect(page.getByRole("button", { name: "Перейти к оплате", exact: true })).toHaveCount(0);
	await page.getByRole("link", { name: "К билетам", exact: true }).click();
	await expect(ticketCard(page, fixture.types[0]).getByRole("button", { name: "Купить билет", exact: true })).toBeEnabled();
	await worker(request);
	const after = await facts(request);
	expect(after.orders.length).toBe(settled.orders.length);
	expect(after.tickets.map(ticket => ticket.id).sort((a, b) => a - b)).toEqual(settled.tickets.map(ticket => ticket.id).sort((a, b) => a - b));
	expect(after.items).toBe(settled.items);
});

test("E2: partial and full refunds preserve original tickets and show their validity", async ({ page, request }) =>
{
	const fixture = readFixture();
	await prepareCart(page, fixture, [0, 0]);
	await calculate(page, fixture);
	const order = await reserve(page, fixture);
	const bankOrderId = await goToBank(page, order);
	await bankAction(page);
	await advanceOrder(request, order.orderRef);
	for (const [state, expected] of [["half_refunded", "Часть денег за заказ возвращена"], ["refunded", "Деньги за заказ возвращены полностью"]])
	{
		await privateJson(request, "http://providers:8081/__control", { action: "order", bankOrderId, state });
		await worker(request);
		await page.reload();
		await expect(page.getByTestId("order-status")).toContainText(expected);
		await expect(page.getByRole("link", { name: "Условия возврата" })).toHaveCount(state === "refunded" ? 0 : 1);
		await expect(page.getByText(/исходные копии всех билетов/)).toBeVisible();
		await page.getByRole("button", { name: "Показать билеты" }).click();
		await expect(page.getByRole("combobox", { name: "Выберите билет" }).getByRole("option")).toHaveCount(2);
		await expect(page.getByRole("button", { name: /оплат[уе]/i })).toHaveCount(0);
	}
});

test("E2: fixed discount keeps a one-ruble minimum on each ticket without Web Locks", async ({ page, request }) =>
{
	await page.addInitScript(() => Object.defineProperty(navigator, "locks", { value: undefined }));
	const fixture = readFixture();
	const cart = await prepareCart(page, fixture, [0, 1], fixture.promos.fixed);
	const visitor = page.getByTestId("cart-item").last().getByRole("combobox");
	await calculate(page, fixture);
	await purchaseConsent(page).check();
	await visitor.selectOption(String(fixture.types[2].id));
	await expect(page.getByTestId("order-quote")).toHaveCount(0);
	await expect(page.locator("summary.bar strong")).toHaveText("250 ₽");
	await visitor.selectOption(String(fixture.types[1].id));
	const quote = await calculate(page, fixture);
	expect(quote.items.map(item => item.finalPrice)).toEqual([1, 200]);
	expect(quote.items.map(item => item.discountAmount)).toEqual([99, 100]);
	expect(quote.total).toBe(201);
	await expect(purchaseConsent(page)).not.toBeChecked();
	const order = await reserve(page, fixture);
	const other = await page.context().newPage();
	await other.goto(fixture.shopUrl + "/tickets/result");
	await expect(other.getByRole("button", { name: "Перейти к оплате" })).toBeEnabled();
	await expect(other.getByRole("timer")).toBeVisible();
	const bankId = await goToBank(page, order);
	const bank = await privateJson(request, `http://providers:8081/__control/orders/${bankId}`);
	expect(bank.amount).toBe(20_100);
	expect(bank.basket.cartItems.items.map(item => item.itemAmount)).toEqual([100, 20_000]);
	await bankAction(page);
	await expect(page.getByTestId("order-status")).toContainText("Оплата подтверждена");
	expect(await page.evaluate(() => navigator.locks === undefined)).toBe(true);
	await expect(other.getByTestId("order-status")).toContainText("Оплата подтверждена");
	await expect(other.getByRole("timer")).toHaveCount(0);
	await expect(other.getByRole("button", { name: /к оплате|Продолжить оплату/ })).toHaveCount(0);
	await other.close();
	const snapshot = await advanceOrder(request, order.orderRef);
	const tickets = snapshot.tickets.filter(ticket => cart.names.includes(ticket.personName));
	expect(tickets).toHaveLength(2);
	const messages = await assertDelivery(page, request, cart, tickets);
	expect(messages[0].subject).toBe(`Билеты к заказу #${order.orderNumber}` + (messages.length > 1 ? `, письмо 1 из ${messages.length}` : ""));
});

test("E2: an unstarted reservation expires in real time and restores the last place", async ({ page, request }) =>
{
	const fixture = readFixture();
	const providersBefore = await providerSnapshot(request);
	let other;
	try
	{
		await privateJson(request, "http://control:8001/reservation", { seconds: 5 });
		await prepareCart(page, fixture, [2]);
		await calculate(page, fixture);
		const beforeReserve = Date.now();
		const order = await reserve(page, fixture);
		const expires = Date.parse(order.expiresAt);
		expect(expires).toBeGreaterThan(beforeReserve);
		expect(expires).toBeLessThanOrEqual(beforeReserve + 10_000);
		await expect.poll(() => Date.now(), { timeout: 15_000, intervals: [100] }).toBeGreaterThan(expires + 1_000);
		await expect(page.getByTestId("order-status")).toContainText("Срок оплаты истёк");
		await expect(page.getByRole("timer")).toHaveCount(0);
		await expect(page.getByRole("button", { name: "Перейти к оплате", exact: true })).toHaveCount(0);
		await worker(request);
		const recorded = orderFact(await facts(request), order.orderRef);
		expect(recorded).toMatchObject({ reservationState: "released", paymentState: "closed", fulfillmentState: "pending" });
		expect((await providerSnapshot(request)).registrationCalls).toBe(providersBefore.registrationCalls);
		await refreshResult(page, order.orderRef);
		await expect(page.getByTestId("order-status")).toHaveText("Заказ не был оплачен. Бронь снята.");
		await expect(page.getByRole("link", { name: "Оформить другой заказ", exact: true })).toBeVisible();
		other = await page.context().newPage();
		await openShop(other, fixture);
		const available = ticketCard(other, fixture.types[2]);
		await expect(available.getByRole("button", { name: "Купить билет", exact: true })).toBeEnabled();
	}
	finally
	{
		await privateJson(request, "http://control:8001/reservation", { seconds: 1200 });
		if (other && !other.isClosed()) await other.close();
	}
});

test("E2: a new basket after expiry can verify the old payment without losing either order", async ({ page, request }) =>
{
	const fixture = readFixture();
	try
	{
		await privateJson(request, "http://control:8001/reservation", { seconds: 10 });
		await prepareCart(page, fixture, [0]);
		await calculate(page, fixture);
		const old = await reserve(page, fixture);
		const bankId = await goToBank(page, old);
		await privateJson(request, "http://providers:8081/__control", { action: "order", bankOrderId: bankId, state: "paid" });
		const returnUrl = await page.getByRole("link", { name: "Вернуться к заказу", exact: true }).getAttribute("href");
		expect(new URL(returnUrl).searchParams.get("checkout")).toBe(old.orderRef);
		// The buyer closes the bank page instead of following its return link.
		await page.goto(fixture.shopUrl + "/tickets/result");
		await expect(page.getByTestId("order-status")).toContainText("Срок оплаты истёк", { timeout: 15_000 });
		const originalTab = await page.context().newPage();
		await originalTab.goto(fixture.shopUrl + "/tickets/result");
		await expect(originalTab.getByRole("button", { name: "Обновить статус" })).toBeEnabled();
		await privateJson(request, "http://control:8001/reservation", { seconds: 1200 });
		await prepareCart(page, fixture, [0]);
		await calculate(page, fixture);
		const next = await reserve(page, fixture);
		const ledger = await assertPrivateLedger(page, next.orderRef);
		await originalTab.reload();
		await expect(originalTab.getByRole("heading", { name: `Заказ #${old.orderNumber}`, exact: true })).toBeVisible();
		await expect(originalTab.getByRole("button", { name: "Обновить статус" })).toBeEnabled();
		await originalTab.close();
		await expect(page.getByRole("button", { name: "Оплатить новый заказ", exact: true })).toHaveCount(0);
		const verified = apiResponse(page, "POST", `${prefix}/orders/${old.orderRef}/payment-check`);
		await page.getByRole("button", { name: "Проверить предыдущий заказ", exact: true }).click();
		expect(await (await verified).json()).toMatchObject({ orderRef: old.orderRef, paymentState: "paid" });
		await expect(page.getByRole("main")).toContainText("уже оплачен");
		await expect(page.getByRole("button", { name: "Оплатить новый заказ", exact: true })).toBeVisible();
		const restored = await page.context().newPage();
		await restored.goto(returnUrl);
		await expect(restored.getByRole("heading", { name: `Заказ #${old.orderNumber}`, exact: true })).toBeVisible();
		await expect(restored.getByTestId("order-status")).toContainText("Оплата подтверждена");
		await expect(restored.getByRole("button", { name: /оплат[уе]/i })).toHaveCount(0);
		await assertPrivateLedger(restored, next.orderRef);
		await restored.close();
		await page.getByRole("link", { name: `Заказ #${old.orderNumber}`, exact: true }).click();
		await expect(page.getByTestId("order-status")).toContainText("Оплата подтверждена");
		await page.goto(fixture.shopUrl + "/tickets/result");
		await expect(page.getByRole("heading", { name: `Заказ #${next.orderNumber}`, exact: true })).toBeVisible();
		expect(await assertPrivateLedger(page, next.orderRef)).toEqual(ledger);
		await expect(page.getByRole("button", { name: "Обновить статус" })).toBeEnabled();
		const before = await providerSnapshot(request);
		await page.evaluate(key => localStorage.setItem(key, "{"), `indiecon.checkout.v1:${prefix}:${fixture.saleKey}:order:damaged`);
		await page.goto(fixture.shopUrl + "/tickets");
		await expect(page.getByText(/Некоторые предыдущие заказы не удалось прочитать/)).toBeVisible();
		const latest = page.locator(".saved-order");
		await expect(latest).toContainText(`Заказ #${next.orderNumber}`);
		await expect(latest.locator("strong")).toHaveText(new Intl.NumberFormat("ru-RU", {
			style: "currency", currency: "RUB", maximumFractionDigits: 0,
		}).format(next.total));
		await expect(latest).toContainText("Забронирован · Время на оплату —");
		await page.getByText("Предыдущие заказы (1)", { exact: true }).click();
		await expect(page.getByRole("link", { name: `Заказ #${old.orderNumber}`, exact: true })).toBeVisible();
		await expect(page.locator(".history li")).toContainText("Оплачен");
		expect((await providerSnapshot(request)).appStatusGets).toBe(before.appStatusGets);
	}
	finally
	{
		await privateJson(request, "http://control:8001/reservation", { seconds: 1200 });
	}
});

test("E2: staff sees paid purchase facts and can change only the visitor details", async ({ page, request }) =>
{
	const fixture = readFixture();
	const cart = await prepareCart(page, fixture, [1], fixture.promos.fixed);
	const quote = await calculate(page, fixture);
	expect(quote.total).toBe(200);
	expect(quote.items[0]).toMatchObject({ basePrice: 300, discountAmount: 100, finalPrice: 200, promoApplied: true });
	const order = await reserve(page, fixture);
	const bankId = await goToBank(page, order);
	await bankAction(page);
	const before = await advanceOrder(request, order.orderRef);
	const ticket = before.tickets.find(value => value.personName === cart.names[0]);
	expect(ticket).toBeDefined();
	await assertDelivery(page, request, cart, [ticket]);
	const staff = await page.context().newPage();
	await login(staff, fixture, "organizer");
	await openEvent(staff, fixture);
	await staff.getByRole("link", { name: "Список билетов", exact: true }).click();
	await expect(staff.getByRole("heading", { name: `Билеты · ${fixture.event.name}`, exact: true })).toBeVisible();
	await staff.getByRole("searchbox", { name: "Поиск", exact: true }).fill(cart.names[0]);
	const filtered = apiResponse(staff, "POST", `/api/events/${fixture.event.id}/tickets/page`);
	await staff.getByRole("button", { name: "Применить", exact: true }).click();
	const listResponse = await filtered;
	expect(listResponse.status()).toBe(200);
	const original = (await listResponse.json()).items.find(value => value.id === ticket.id);
	expect(original).toMatchObject({ onlinePurchase: true, price: 200, promocode: fixture.promos.fixed, typeId: fixture.types[1].id, dayOffsets: [0, 1] });
	const row = staff.getByRole("row").filter({ has: staff.getByRole("cell", { name: cart.names[0], exact: true }) });
	const purchasePath = `/api/tickets/${ticket.id}/purchase`;
	const purchaseLoaded = apiResponse(staff, "GET", purchasePath);
	await row.getByRole("button", { name: "Билет", exact: true }).click();
	const purchaseResponse = await purchaseLoaded;
	expect(purchaseResponse.status()).toBe(200);
	const purchase = await purchaseResponse.json();
	expect(purchase).toMatchObject({ buyerEmail: cart.email, bankOrderId: bankId, basePrice: 300, discountAmount: 100, finalPrice: 200, promoCode: fixture.promos.fixed });
	const view = staff.getByRole("dialog", { name: "Просмотр билета", exact: true });
	await expect(view.getByRole("heading", { name: "Онлайн-покупка", exact: true })).toBeVisible();
	await expect(view.getByText(cart.email, { exact: true })).toBeVisible();
	await expect(view.getByText(bankId, { exact: true })).toBeVisible();
	await expect(view.getByText("Куплен со скидкой", { exact: true })).toBeVisible();
	await expect(view.getByText("100 ₽ от 300 ₽", { exact: true })).toBeVisible();
	await expect(view.getByText(fixture.promos.fixed, { exact: true })).toBeVisible();
	await view.getByRole("button", { name: "Закрыть", exact: true }).click();
	await row.getByRole("button", { name: `Редактировать билет ${ticket.code}`, exact: true }).click();
	const editor = staff.getByRole("dialog", { name: "Редактирование билета", exact: true });
	await expect(editor.getByLabel("Тип билета", { exact: true })).toBeDisabled();
	await expect(editor.getByLabel("Промокод", { exact: true })).toHaveJSProperty("readOnly", true);
	await expect(editor.getByLabel("Цена (в рублях)", { exact: true })).toHaveJSProperty("readOnly", true);
	await expect(editor.getByLabel("Цена (в рублях)", { exact: true })).toHaveValue("200");
	await expect(editor.locator('input[type="date"], input[type="datetime-local"], input[type="checkbox"]')).toHaveCount(0);
	await expect(editor.getByLabel("Посетитель", { exact: true })).toBeEditable();
	await expect(editor.getByLabel("Ссылка на посетителя", { exact: true })).toBeEditable();
	const csrf = (await staff.context().cookies(fixture.adminUrl)).find(cookie => cookie.name === "csrf_access_token");
	expect(!!csrf, "The actual staff browser session supplies the CSRF token").toBe(true);
	const forged = await staff.request.post(`${fixture.adminUrl}/api/tickets/${ticket.id}`, {
		headers: { "X-CSRF-TOKEN": csrf.value },
		data: { personName: original.personName, personLink: original.personLink, typeId: fixture.types[0].id, price: 1, promocode: "FORGED" },
	});
	expect(forged.status()).toBe(409);
	expect((await forged.json()).code).toBe("online_ticket_immutable");
	const correctedName = `${cart.names[0]} исправлен`;
	const correctedLink = "https://visitor.test/corrected";
	await editor.getByLabel("Посетитель", { exact: true }).fill(correctedName);
	await editor.getByLabel("Ссылка на посетителя", { exact: true }).fill(correctedLink);
	const changed = apiResponse(staff, "POST", `/api/tickets/${ticket.id}`);
	const purchaseRefreshed = apiResponse(staff, "GET", purchasePath);
	await editor.getByRole("button", { name: "Подтвердить", exact: true }).click();
	const changeResponse = await changed;
	expect(changeResponse.status()).toBe(200);
	expectJsonRequest(changeResponse.request());
	expect(Object.keys(changeResponse.request().postDataJSON()).sort()).toEqual(["personLink", "personName"]);
	const updated = await changeResponse.json();
	expect(updated).toMatchObject({ id: ticket.id, personName: correctedName, personLink: correctedLink, onlinePurchase: true });
	for (const key of ["code", "eventId", "typeId", "price", "promocode", "dayOffsets", "validDates"])
		expect(updated[key], `Visitor correction preserves ${key}`).toEqual(original[key]);
	await expect(editor).toBeHidden();
	await expect(view).toBeVisible();
	const updatedPurchase = await purchaseRefreshed;
	expect(updatedPurchase.status()).toBe(200);
	expect(await updatedPurchase.json()).toEqual(purchase);
	await view.getByRole("button", { name: "Закрыть", exact: true }).click();
	const after = await facts(request);
	const persisted = after.tickets.find(value => value.id === ticket.id);
	expect(persisted).toMatchObject({ personName: correctedName, price: 200, orderItemId: ticket.orderItemId, deleted: false });
	expect(after.items).toBe(before.items);
	expect(after.attempts).toBe(before.attempts);
	await staff.reload();
	await expect(staff.getByRole("heading", { name: `Билеты · ${fixture.event.name}`, exact: true })).toBeVisible();
	await expect(staff.getByRole("row").filter({ has: staff.getByRole("cell", { name: correctedName, exact: true }) })).toBeVisible();
	await staff.close();
	await refreshResult(page, order.orderRef);
	await page.getByRole("button", { name: "Показать билеты" }).click();
	const png = await saveDisplayedTicket(page, 1, cart.names[0], "Билет.png");
	expect((await decodePng(page, png)).code).toBe(ticket.code);
});

test("E2: killing a worker during leased bank IO recovers after the real lease deadline", async ({ page, request }) =>
{
	const fixture = readFixture();
	const cart = await prepareCart(page, fixture, [0]);
	await calculate(page, fixture);
	const order = await reserve(page, fixture);
	const bankId = await goToBank(page, order);
	// No redirect. Only the worker should see the bank's result.
	await privateJson(request, "http://providers:8081/__control", { action: "order", bankOrderId: bankId, state: "paid" });
	await page.goto(fixture.shopUrl + "/tickets/result");
	await expect(page.getByTestId("order-status")).toBeVisible();
	const providersBefore = await providerSnapshot(request);
	await configureProviders(request, { holdNextStatus: true });
	let stopped = false;
	let leasedJob;
	try
	{
		expect(await privateJson(request, "http://control:8001/worker/start", {})).toMatchObject({ started: true });
		await expect.poll(async () => (await providerSnapshot(request)).activeHeldStatus, { timeout: 8_000, intervals: [100] }).toBeGreaterThan(0);
		const snapshot = await facts(request);
		const recorded = orderFact(snapshot, order.orderRef);
		if (!Array.isArray(snapshot.jobs)) throw new Error("Expose private job lease metadata in /facts for the worker-crash proof");
		leasedJob = snapshot.jobs.find(job => job.kind === "reconcile_payment" && job.referenceId === recorded.id && job.state === "leased");
		expect(leasedJob, "The held bank request belongs to this order's committed job lease").toBeDefined();
		expect(leasedJob.leasedTokenPresent).toBe(true);
		expect(Number.isFinite(Date.parse(leasedJob.leaseUntil))).toBe(true);
		expect(snapshot.tickets.filter(ticket => cart.names.includes(ticket.personName))).toHaveLength(0);
		expect((await privateJson(request, "http://control:8001/worker")).running).toBe(true);
		expect(await privateJson(request, "http://control:8001/worker/stop", {})).toMatchObject({ stopped: true });
		stopped = true;
	}
	finally
	{
		// Release the provider peer even if a proof assertion fails; never leave a
		// blocked status socket or this test's own worker running for the next case.
		try { await privateJson(request, "http://providers:8081/__control", { action: "release-status" }); }
		finally { if (!stopped) await privateJson(request, "http://control:8001/worker/stop", {}); }
	}
	await expect.poll(async () => (await providerSnapshot(request)).activeHeldStatus, { intervals: [100] }).toBe(0);
	const interrupted = await facts(request);
	expect(interrupted.jobs.find(job => job.id === leasedJob.id)).toMatchObject({ state: "leased", leasedTokenPresent: true });
	expect(interrupted.tickets.filter(ticket => cart.names.includes(ticket.personName))).toHaveLength(0);
	const deadline = Date.parse(leasedJob.leaseUntil) + 1_000;
	await expect.poll(() => Date.now(), { timeout: 20_000, intervals: [250] }).toBeGreaterThan(deadline);
	expect(await privateJson(request, "http://control:8001/worker/start", {})).toMatchObject({ started: true });
	try
	{
		await expect.poll(async () => (await privateJson(request, "http://control:8001/worker")).running, { timeout: 12_000, intervals: [250] }).toBe(false);
	}
	finally { await privateJson(request, "http://control:8001/worker/stop", {}); }
	const recovered = await advanceOrder(request, order.orderRef);
	expect(recovered.jobs.find(job => job.id === leasedJob.id).leasedTokenPresent).toBe(false);
	const tickets = recovered.tickets.filter(ticket => cart.names.includes(ticket.personName));
	expect(tickets).toHaveLength(1);
	const providers = await providerSnapshot(request);
	expect(providers.blockedStatusRequests).toBe(providersBefore.blockedStatusRequests + 1);
	expect(providers.registrationCalls).toBe(providersBefore.registrationCalls);
	expect(providers.orders.find(value => value.bankOrderId === bankId).state).toBe("paid");
	await assertDelivery(page, request, cart, tickets);
	await refreshResult(page, order.orderRef);
	await expect(page.getByTestId("order-status")).toContainText("Билеты отправлены на вашу почту");
});

test("E2: a manual status check recovers an error without polling or replacing the order", async ({ page, request }) =>
{
	const fixture = readFixture();
	await prepareCart(page, fixture, [0]);
	await calculate(page, fixture);
	const initialStatus = page.waitForResponse(response => response.request().method() === "GET"
		&& new URL(response.url()).pathname.startsWith(`${prefix}/orders/`));
	const order = await reserve(page, fixture);
	expect((await initialStatus).status()).toBe(200);
	const check = page.getByRole("button", { name: "Обновить статус", exact: true });
	await expect(check).toBeEnabled();
	const identity = await assertPrivateLedger(page);
	const fingerprint = await intentFingerprint(page);
	const before = await facts(request);
	const providersBefore = await providerSnapshot(request);
	const path = `${prefix}/orders/${order.orderRef}`;
	const timer = page.getByRole("timer");
	await expect(timer).toHaveText(/^Время на оплату — \d{2}:\d{2}$/);
	async function remainingSeconds()
	{
		const [minutes, seconds] = (await timer.innerText()).slice(-5).split(":").map(Number);
		return minutes * 60 + seconds;
	}
	const initialTime = await remainingSeconds();
	expect(Math.abs(initialTime - (Date.parse(order.expiresAt) - Date.now()) / 1000)).toBeLessThan(2);
	await page.waitForTimeout(5_500);
	expect(await remainingSeconds()).toBeLessThan(initialTime);
	expect((await providerSnapshot(request)).appStatusGets).toBe(providersBefore.appStatusGets);
	audits.get(page.context()).entries[0].expectHttpFailure({ origin: fixture.shopUrl, method: "GET", path, status: 502 });
	const failed = page.waitForResponse(response => response.request().method() === "GET"
		&& new URL(response.url()).pathname === path && response.status() === 502, { timeout: 40_000 });
	await configureProviders(request, { statusResponses: ["lost_response"] });
	await check.click();
	expect((await failed).status()).toBe(502);
	await expect(page.getByRole("alert")).toBeVisible();
	await expect(page.getByRole("alert")).not.toBeEmpty();
	const manual = apiResponse(page, "GET", path);
	await check.click();
	expect((await (await manual).json()).orderRef).toBe(order.orderRef);
	await expect(page.getByRole("alert")).toHaveCount(0);
	await expect(page.getByTestId("order-status")).toContainText("Билеты забронированы");
	expect(await assertPrivateLedger(page)).toEqual(identity);
	expect(await intentFingerprint(page)).toBe(fingerprint);
	const after = await facts(request);
	expect(after.orders).toEqual(before.orders);
	expect(after.items).toBe(before.items);
	expect(after.attempts).toBe(before.attempts);
	expect(after.tickets).toEqual(before.tickets);
	expect(orderFact(after, order.orderRef)).toMatchObject({ reservationState: "held", paymentState: "not_started", fulfillmentState: "pending" });
	const providers = await providerSnapshot(request);
	expect(providers.appStatusResponsesDropped).toBe(providersBefore.appStatusResponsesDropped + 1);
	expect(providers.appStatusGets).toBeGreaterThanOrEqual(providersBefore.appStatusGets + 2);
	expect(providers.registrationCalls).toBe(providersBefore.registrationCalls);
	expect(providers.orders).toEqual(providersBefore.orders);
});

test("E2: a lost registration response is recovered without registering the merchant intent twice", async ({ page, request }) =>
{
	const fixture = readFixture();
	const before = await facts(request);
	const providerBefore = await providerSnapshot(request);
	await prepareCart(page, fixture, [0]);
	await calculate(page, fixture);
	const order = await reserve(page, fixture);
	const identity = await assertPrivateLedger(page);
	await configureProviders(request, { registration: ["lost_response"] });
	const started = apiResponse(page, "POST", `${prefix}/orders/${order.orderRef}/payment`);
	await page.getByRole("button", { name: "Перейти к оплате", exact: true }).click();
	const unknown = await started;
	expect(unknown.status()).toBe(202);
	expect((await unknown.json()).paymentUrl).toBeNull();
	await expect(page).toHaveURL(/^https:\/\/shop\.test\/tickets\/result\/?$/);
	await worker(request);
	await page.reload();
	await expect(page.getByTestId("order-status")).toBeVisible();
	expect(await assertPrivateLedger(page)).toEqual(identity);
	const retried = apiResponse(page, "POST", `${prefix}/orders/${order.orderRef}/payment`);
	await page.getByRole("button", { name: "Продолжить оплату", exact: true }).click();
	expect((await retried).status()).toBe(202);
	await worker(request);
	const providers = await providerSnapshot(request);
	expect(providers.registrationCalls).toBe(providerBefore.registrationCalls + 1);
	const previousBankIds = new Set(providerBefore.orders.map(value => value.bankOrderId));
	const registered = providers.orders.filter(value => !previousBankIds.has(value.bankOrderId));
	expect(registered).toHaveLength(1);
	expect(registered[0].statusCalls).toBeGreaterThan(0);
	expect(providers.orders.filter(value => value.merchantOrderId === registered[0].merchantOrderId)).toHaveLength(1);
	const after = await facts(request);
	expect(after.orders.length).toBe(before.orders.length + 1);
	expect(after.attempts).toBe(before.attempts + 1);
	expect(after.tickets.map(ticket => ticket.id).sort((a, b) => a - b)).toEqual(before.tickets.map(ticket => ticket.id).sort((a, b) => a - b));
	expect(orderFact(after, order.orderRef)).toMatchObject({ reservationState: "held", fulfillmentState: "pending" });
	await expect(page.getByRole("link", { name: "Оформить другой заказ", exact: true })).toHaveCount(0);
});

test("E2: reserving the last place disables it in the catalog for another tab", async ({ page, request }) =>
{
	const fixture = readFixture();
	await prepareCart(page, fixture, [2]);
	await calculate(page, fixture);
	const order = await reserve(page, fixture);
	await worker(request, 1);
	const other = await page.context().newPage();
	await openShop(other, fixture);
	const reserved = ticketCard(other, fixture.types[2]);
	await expect(reserved).toContainText("Все места временно забронированы");
	await expect(reserved.getByRole("button")).toHaveCount(0);
	const snapshot = await facts(request);
	expect(orderFact(snapshot, order.orderRef)).toMatchObject({ reservationState: "held", paymentState: "not_started", fulfillmentState: "pending" });
	await other.close();
});

for (const [label, action] of [["cancel", "Вернуться без оплаты"], ["decline", "Отклонить платёж"]])
	test(`E2: bank ${label} keeps the reservation until definitive closure is known`, async ({ page, request }) =>
	{
		const fixture = readFixture();
		const before = await facts(request);
		const cart = await prepareCart(page, fixture, [0]);
		await calculate(page, fixture);
		const order = await reserve(page, fixture);
		await goToBank(page, order);
		await bankAction(page, action);
		await worker(request);
		await refreshResult(page, order.orderRef);
		const after = await facts(request);
		const recorded = orderFact(after, order.orderRef);
		expect(recorded.reservationState).toBe("held");
		expect(recorded.fulfillmentState).toBe("pending");
		expect(["pending", "unknown", "manual_review"]).toContain(recorded.paymentState);
		expect(after.tickets.map(ticket => ticket.id).sort((a, b) => a - b)).toEqual(before.tickets.map(ticket => ticket.id).sort((a, b) => a - b));
		expect((await deliveredMessages(request, cart.email))).toHaveLength(0);
		await expect(page.getByRole("link", { name: "Оформить другой заказ", exact: true })).toHaveCount(0);
		await expect(page.getByTestId("order-status")).not.toContainText("Бронь снята");
	});

test("E2: a failed status check on retry keeps the original reservation without a second registration", async ({ page, request }) =>
{
	const fixture = readFixture();
	try
	{
		await prepareCart(page, fixture, [0]);
		await calculate(page, fixture);
		const order = await reserve(page, fixture);
		const bankId = await goToBank(page, order);
		const check = apiResponse(page, "POST", `${prefix}/orders/${order.orderRef}/payment-check`);
		await bankAction(page, "Отклонить платёж");
		expect(await (await check).json()).toMatchObject({ retryAttempt: 1 });
		const before = await providerSnapshot(request);
		const path = `${prefix}/orders/${order.orderRef}/payment`;
		const resume = page.getByRole("button", { name: "Продолжить оплату", exact: true });
		const retry = page.getByRole("button", { name: "Повторить оплату", exact: true });
		await expect(resume).toHaveCount(0);
		await configureProviders(request, { statusFailures: 1 });
		const unavailable = apiResponse(page, "POST", path);
		await retry.click();
		expect((await unavailable).status()).toBe(202);
		await expect(page.getByText(/Форму оплаты открыть не удалось. Нажмите «Обновить статус»/)).toBeVisible();
		await refreshResult(page, order.orderRef);
		await page.reload();
		await expect(page.getByText(/Форму оплаты открыть не удалось/)).toBeVisible();
		await expect(page.getByRole("button", { name: "Обновить статус" })).toBeEnabled();
		await expect(resume).toHaveCount(0);
		await expect(retry).toHaveCount(0);
		const after = await providerSnapshot(request);
		expect(after.statusRequests).toBe(before.statusRequests + 1);
		expect(after.registrationCalls).toBe(before.registrationCalls);
		expect((await privateJson(request, `http://providers:8081/__control/orders/${bankId}`)).state).toBe("declined");
		expect(orderFact(await facts(request), order.orderRef)).toMatchObject({ reservationState: "held", fulfillmentState: "pending" });
	}
	finally
	{
		await configureProviders(request);
	}
});

test("E2: retry replaces a declined registration and keeps the existing order and deadline", async ({ page, request }) =>
{
	const fixture = readFixture();
	const before = await facts(request);
	const cart = await prepareCart(page, fixture, [0]);
	await calculate(page, fixture);
	const order = await reserve(page, fixture);
	const first = await goToBank(page, order);
	await bankAction(page, "Отклонить платёж");
	await expect(page.getByTestId("order-status")).toContainText("Платёж не прошёл");
	const second = await goToBank(page, order, "Повторить оплату");
	expect(second).not.toBe(first);
	const previous = await privateJson(request, `http://providers:8081/__control/orders/${first}`);
	const current = await privateJson(request, `http://providers:8081/__control/orders/${second}`);
	expect(previous.state).toBe("declined");
	const original = await request.get(`https://bank.test/payment?mdOrder=${first}`);
	expect(original.status()).toBe(200);
	expect(await original.text()).not.toContain('value="pay"');
	expect(current.expiresAt).toBe(previous.expiresAt);
	expect(current.basket).toEqual(previous.basket);
	await bankAction(page);
	const settled = await advanceOrder(request, order.orderRef);
	expect(settled.orders.length).toBe(before.orders.length + 1);
	expect(settled.attempts).toBe(before.attempts + 2);
	expect(settled.tickets.length).toBe(before.tickets.length + 1);
	expect(await deliveredMessages(request, cart.email)).toHaveLength(1);
});

test("E2: bank-confirmed expiry closes the unpaid order and releases its reservation", async ({ page, request }) =>
{
	const fixture = readFixture();
	const before = await facts(request);
	const cart = await prepareCart(page, fixture, [0]);
	await calculate(page, fixture);
	const order = await reserve(page, fixture);
	const bankId = await goToBank(page, order);
	await privateJson(request, "http://providers:8081/__control", { action: "order", bankOrderId: bankId, state: "expired" });
	await page.getByRole("link", { name: "Вернуться к заказу", exact: true }).click();
	await expect(page).toHaveURL(/^https:\/\/shop\.test\/tickets\/result\/?$/);
	await expect.poll(async () =>
	{
		await worker(request);
		return orderFact(await facts(request), order.orderRef);
	}, { timeout: 30_000 }).toMatchObject({ reservationState: "released", paymentState: "closed", fulfillmentState: "pending" });
	await refreshResult(page, order.orderRef);
	const after = await facts(request);
	expect(after.tickets.map(ticket => ticket.id).sort((a, b) => a - b)).toEqual(before.tickets.map(ticket => ticket.id).sort((a, b) => a - b));
	expect(await deliveredMessages(request, cart.email)).toHaveLength(0);
	await expect(page.getByTestId("order-status")).toContainText("Бронь снята");
});

test("E2: a paid order is reconciled and delivered when no bank callback arrives", async ({ page, request }) =>
{
	const fixture = readFixture();
	const cart = await prepareCart(page, fixture, [1]);
	await calculate(page, fixture);
	const order = await reserve(page, fixture);
	await configureProviders(request, { callbackEnabled: false });
	const bankId = await goToBank(page, order);
	const before = await providerSnapshot(request);
	await privateJson(request, "http://providers:8081/__control", { action: "order", bankOrderId: bankId, state: "paid" });
	await page.goto(fixture.shopUrl + "/tickets/result");
	await expect(page.getByTestId("order-status")).toBeVisible();
	const snapshot = await advanceOrder(request, order.orderRef);
	const observed = await providerSnapshot(request);
	expect(observed.callbackAttempts).toBe(before.callbackAttempts);
	expect(observed.orders.find(value => value.bankOrderId === bankId).statusCalls).toBeGreaterThan(0);
	await refreshResult(page, order.orderRef);
	await expect(page.getByTestId("order-status")).toContainText("Билеты отправлены на вашу почту");
	const tickets = snapshot.tickets.filter(ticket => cart.names.includes(ticket.personName));
	expect(tickets).toHaveLength(1);
	await assertDelivery(page, request, cart, tickets);
});

test("E2: unknown SMTP acceptance retries the same message without issuing new tickets", async ({ page, request }) =>
{
	test.setTimeout(180_000);
	const fixture = readFixture();
	const cart = await prepareCart(page, fixture, [0]);
	await calculate(page, fixture);
	const order = await reserve(page, fixture);
	await configureProviders(request, { smtp: ["lost_response"] });
	await goToBank(page, order);
	await bankAction(page);
	const issued = await advanceOrder(request, order.orderRef, "issued");
	const issuedTickets = issued.tickets.filter(ticket => cart.names.includes(ticket.personName));
	expect(issuedTickets).toHaveLength(1);
	const completed = await advanceOrder(request, order.orderRef);
	expect(completed.tickets.filter(ticket => cart.names.includes(ticket.personName)).map(ticket => ticket.id)).toEqual(issuedTickets.map(ticket => ticket.id));
	expect(completed.items).toBe(issued.items);
	expect(completed.attempts).toBe(issued.attempts);
	const messages = await deliveredMessages(request, cart.email);
	expect(messages).toHaveLength(2);
	expect(messages[0].acknowledged).toBe(false);
	expect(messages[1].acknowledged).toBe(true);
	expect(messages[0].messageId).toBe(messages[1].messageId);
	expect(messages[0].rawBase64).toBe(messages[1].rawBase64);
	const image = await decodePng(page, messages[1].attachments[0].base64);
	expect(image.code).toBe(issuedTickets[0].code);
	await refreshResult(page, order.orderRef);
	await expect(page.getByTestId("order-status")).toContainText("Билеты отправлены на вашу почту");
});

test("E2: a twenty-ticket basket is capped and delivered as numbered MIME parts without losing attachments", async ({ page, request }) =>
{
	test.setTimeout(180_000);
	const fixture = readFixture();
	const cart = await prepareCart(page, fixture, Array.from({ length: 20 }, () => 0));
	await expect(page.getByTestId("cart-item")).toHaveCount(20);
	for (const type of fixture.types.slice(0, 2))
		await expect(ticketCard(page, type).getByRole("button", { name: /^(Купить|Добавить) билет$/ })).toBeDisabled();
	const quote = await calculate(page, fixture);
	expect(quote.items).toHaveLength(20);
	expect(quote.total).toBe(2_000);
	const order = await reserve(page, fixture);
	await goToBank(page, order);
	await bankAction(page);
	const snapshot = await advanceOrder(request, order.orderRef);
	const tickets = snapshot.tickets.filter(ticket => cart.names.includes(ticket.personName));
	expect(tickets).toHaveLength(20);
	const messages = await assertDelivery(page, request, cart, tickets);
	expect(messages.length).toBeGreaterThan(1);
	for (let index = 0; index < messages.length; index++)
		expect(messages[index].subject).toBe(`Билеты к заказу #${order.orderNumber}, письмо ${index + 1} из ${messages.length}`);
	await refreshResult(page, order.orderRef);
	await expect(page.getByTestId("order-status")).toContainText("Билеты отправлены на вашу почту");
});

test("E2: losing the reservation acknowledgement recovers the exact saved order after reload", async ({ page, request }) =>
{
	await page.addInitScript(() => Object.defineProperty(globalThis.crypto, "randomUUID", { value: undefined }));
	const fixture = readFixture();
	const before = await facts(request);
	const providersBefore = await providerSnapshot(request);
	await prepareCart(page, fixture, [0]);
	await calculate(page, fixture);
	const path = `${prefix}/${fixture.saleKey}/orders`;
	await configureProviders(request, { reserveResponses: ["lost_response"] });
	audits.get(page.context()).entries[0].expectHttpFailure({ origin: fixture.shopUrl, method: "POST", path, status: 502 });
	const dropped = apiResponse(page, "POST", path);
	await confirmReservation(page);
	const failure = await dropped;
	expect(failure.status()).toBe(502);
	await expect(page.getByRole("heading", { name: "Заказ ожидает подтверждения", exact: true })).toBeVisible();
	const identity = await assertPrivateLedger(page);
	const originalIntent = failure.request().postDataJSON();
	const uuidV4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
	expect(identity.requestId).toMatch(uuidV4);
	expect(identity.paymentRequestId).toMatch(uuidV4);
	expect(identity.requestId).not.toBe(identity.paymentRequestId);
	const committed = await facts(request);
	const oldRefs = new Set(before.orders.map(order => order.reference));
	const created = committed.orders.filter(order => !oldRefs.has(order.reference));
	expect(created).toHaveLength(1);
	expect(created[0]).toMatchObject({ reservationState: "held", paymentState: "not_started", fulfillmentState: "pending" });
	await page.reload();
	await expect(page.getByRole("heading", { name: "Заказ ожидает подтверждения", exact: true })).toBeVisible();
	expect(await assertPrivateLedger(page)).toEqual(identity);
	const recovered = apiResponse(page, "POST", path);
	await page.getByRole("button", { name: "Продолжить заказ", exact: true }).click();
	const response = await recovered;
	expect(response.status()).toBe(200);
	const retryIntent = response.request().postDataJSON();
	expect(JSON.stringify(retryIntent) === JSON.stringify(originalIntent), "Recovery reuses the exact persisted request, including the guest secret").toBe(true);
	const order = await response.json();
	expect(order.orderRef).toBe(created[0].reference);
	await expect(page).toHaveURL(/^https:\/\/shop\.test\/tickets\/result\/?$/);
	const after = await facts(request);
	expect(after.orders.length).toBe(before.orders.length + 1);
	expect(after.items).toBe(before.items + 1);
	expect(after.attempts).toBe(before.attempts);
	const providers = await providerSnapshot(request);
	expect(providers.appReservePosts).toBe(providersBefore.appReservePosts + 2);
	expect(providers.appResponsesDropped).toBe(providersBefore.appResponsesDropped + 1);
	expect(providers.registrationCalls).toBe(providersBefore.registrationCalls);
});

test("E2: the same browser recovers an order across tabs and discards expired guest access", async ({ page }) =>
{
	const fixture = readFixture();
	await prepareCart(page, fixture, [0]);
	await calculate(page, fixture);
	const order = await reserve(page, fixture);
	const ledger = await assertPrivateLedger(page, order.orderRef);
	const other = await page.context().newPage();
	await other.goto(fixture.shopUrl + "/tickets/result");
	await expect(other.getByRole("heading", { name: `Заказ #${order.orderNumber}`, exact: true })).toBeVisible();
	await expect(other.getByRole("button", { name: "Перейти к оплате" })).toBeEnabled();
	expect(await assertPrivateLedger(other, order.orderRef)).toEqual(ledger);
	await other.close();
	await page.goto(fixture.shopUrl + "/tickets/result?checkout=unknown");
	await expect(page.getByText(/Заказ не найден в этом браузере/)).toBeVisible();
	await assertPrivateLedger(page, order.orderRef);
	const key = `indiecon.checkout.v1:${prefix}:${fixture.saleKey}`;
	await page.evaluate(key =>
	{
		const saved = JSON.parse(localStorage.getItem(key));
		saved.order.accessExpiresAt = new Date(Date.now() - 1000).toISOString();
		localStorage.setItem(key, JSON.stringify(saved));
	}, key);
	await page.goto(fixture.shopUrl + "/tickets/result");
	await expect(page.getByText(/Заказ не найден в этом браузере/)).toBeVisible();
	expect(await page.evaluate(key => localStorage.getItem(key) === null, key)).toBe(true);
	await page.evaluate(key => localStorage.setItem(key, "{"), key);
	await page.goto(fixture.shopUrl + "/tickets");
	await expect(page.getByText(/Не удалось прочитать сохранённый заказ/)).toBeVisible();
	await expect(ticketCard(page, fixture.types[0]).getByRole("button", { name: "Купить билет", exact: true })).toBeDisabled();
});

test("E2: an acknowledged reservation stays blocked after browser storage fails", async ({ page, request }) =>
{
	await page.addInitScript(() =>
	{
		const setItem = Storage.prototype.setItem;
		Storage.prototype.setItem = function (key, value)
		{
			if (this === localStorage && key.startsWith("indiecon.checkout.v1:") && JSON.parse(value).order)
				throw new DOMException("Test storage capacity", "QuotaExceededError");
			return setItem.call(this, key, value);
		};
	});
	const fixture = readFixture();
	const before = await facts(request);
	await prepareCart(page, fixture, [0]);
	await calculate(page, fixture);
	const accepted = apiResponse(page, "POST", `${prefix}/${fixture.saleKey}/orders`);
	await confirmReservation(page);
	expect((await accepted).status()).toBe(201);
	await expect(page.getByRole("alert")).toContainText("Браузер не смог сохранить заказ");
	await expect(page.getByRole("button", { name: "Продолжить заказ", exact: true })).toBeDisabled();
	await assertPrivateLedger(page);
	const after = await facts(request);
	expect(after.orders.length).toBe(before.orders.length + 1);
	expect(after.attempts).toBe(before.attempts);
});
