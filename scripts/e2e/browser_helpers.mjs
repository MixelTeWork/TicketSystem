import { readFileSync } from "node:fs";
import { expect } from "@playwright/test";

const pageMonitors = new WeakMap();

export function readFixture()
{
	const path = process.env.E2E_FIXTURE;
	if (!path) throw new Error("Set E2E_FIXTURE to the synthetic fixture manifest");
	const fixture = JSON.parse(readFileSync(path, "utf8"));
	if (fixture.adminUrl !== "https://admin.test" || fixture.shopUrl !== "https://shop.test")
		throw new Error("Browser tests require the isolated admin.test/shop.test fixture");
	if (!Number.isSafeInteger(fixture.event?.id) || fixture.event.id < 1 || !fixture.types?.length)
		throw new Error("The synthetic event and ticket types are missing");
	return fixture;
}

export function monitorPage(page)
{
	const requests = [];
	const responses = [];
	const failures = [];
	const errors = [];
	let authPhase = "unspecified";
	let anonymousConsoleBudget = 0;
	const expectedFaults = [];
	function describe(request)
	{
		const url = new URL(request.url());
		return {
			origin: url.origin,
			path: url.pathname,
			method: request.method(),
			contentType: request.headers()["content-type"] ?? null,
			hasBody: request.postDataBuffer() !== null,
			hasCsrf: !!request.headers()["x-csrf-token"],
		};
	}
	const onRequest = request =>
	{
		if (/^https?:/.test(request.url())) requests.push(describe(request));
	};
	const onResponse = response =>
	{
		const details = { ...describe(response.request()), status: response.status() };
		const expectedAnonymous = authPhase === "anonymous" && details.origin === "https://admin.test"
			&& details.path === "/api/user" && details.method === "GET" && details.status === 401;
		if (expectedAnonymous) anonymousConsoleBudget++;
		const fault = expectedFaults.find(value => !value.consumed && value.origin === details.origin && value.path === details.path
			&& value.method === details.method && value.status === details.status);
		if (fault) fault.consumed = true;
		responses.push({ ...details, expectedAnonymous, expectedFault: !!fault });
		if (details.origin === "https://admin.test" && details.method === "POST" && details.status === 200)
		{
			if (details.path === "/api/auth") authPhase = "authenticated";
			if (details.path === "/api/logout" && authPhase === "logging_out") authPhase = "anonymous";
		}
	};
	const onFailure = request =>
	{
		const reason = request.failure()?.errorText ?? "unknown";
		failures.push({ ...describe(request), reason, aborted: reason === "net::ERR_ABORTED" });
	};
	const onError = error => errors.push({ source: "pageerror", message: error.message });
	const onConsole = message =>
	{
		if (message.type() !== "error") return;
		let expectedAnonymous = false;
		let expectedFault = false;
		try
		{
			const source = new URL(message.location().url);
			expectedAnonymous = anonymousConsoleBudget > 0 && source.origin === "https://admin.test" && source.pathname === "/api/user"
				&& /^Failed to load resource: the server responded with a status of 401\b/.test(message.text());
			const fault = expectedFaults.find(value => value.consumed && !value.consoleConsumed && source.origin === value.origin
				&& source.pathname === value.path && new RegExp(`^Failed to load resource: the server responded with a status of ${value.status}\\b`).test(message.text()));
			if (fault) { fault.consoleConsumed = true; expectedFault = true; }
		}
		catch { /* A console error without that exact URL is unexpected. */ }
		if (expectedAnonymous) anonymousConsoleBudget--;
		errors.push({ source: "console", message: message.text(), expectedAnonymous, expectedFault });
	};
	page.on("request", onRequest);
	page.on("response", onResponse);
	page.on("requestfailed", onFailure);
	page.on("pageerror", onError);
	page.on("console", onConsole);
	const monitor = {
		requests,
		responses,
		beginAnonymousSession() { authPhase = "anonymous"; },
		beginLogout() { authPhase = "logging_out"; },
		expectHttpFailure({ origin, method, path, status })
		{
			if (!origin || !method || !path || !Number.isInteger(status) || status < 400 || status > 599)
				throw new Error("An expected HTTP failure requires one exact origin, method, path and status");
			expectedFaults.push({ origin, method, path, status, consumed: false, consoleConsumed: false });
		},
		async finish(testInfo)
		{
			page.off("request", onRequest);
			page.off("response", onResponse);
			page.off("requestfailed", onFailure);
			page.off("pageerror", onError);
			page.off("console", onConsole);
			const unexpected = {
				http: responses.filter(response => response.status >= 400 && !response.expectedAnonymous && !response.expectedFault),
				network: failures.filter(failure => !failure.aborted),
				javascript: errors.filter(error => !error.expectedAnonymous && !error.expectedFault),
				missingExpectedFaults: expectedFaults.filter(fault => !fault.consumed),
			};
			// Store only request metadata, never login bodies, cookies or CSRF values.
			await testInfo.attach("browser-network", {
				body: JSON.stringify({ requests, responses, failures, errors, expectedFaults }, null, 2),
				contentType: "application/json",
			});
			if (testInfo.status === testInfo.expectedStatus)
				expect(unexpected, "Unexpected browser HTTP, network or JavaScript errors").toEqual({ http: [], network: [], javascript: [], missingExpectedFaults: [] });
		},
	};
	pageMonitors.set(page, monitor);
	return monitor;
}

export function beginLogout(page)
{
	pageMonitors.get(page)?.beginLogout();
}

export function apiResponse(page, method, path)
{
	return page.waitForResponse(response => response.request().method() === method && new URL(response.url()).pathname === path);
}

export function expectJsonRequest(request, { csrf = true } = {})
{
	expect(request.headers()["content-type"]).toMatch(/^application\/json(?:;|$)/);
	expect(request.postDataBuffer()).not.toBeNull();
	if (csrf) expect(request.headers()["x-csrf-token"]).toBeTruthy();
}

export function expectEmptyRequest(request, { csrf = true } = {})
{
	expect(request.postDataBuffer()).toBeNull();
	expect(request.headers()["content-type"]).toBeUndefined();
	if (csrf) expect(request.headers()["x-csrf-token"]).toBeTruthy();
}

export async function login(page, fixture, actor = "organizer")
{
	pageMonitors.get(page)?.beginAnonymousSession();
	await page.goto(`${fixture.adminUrl}/auth`);
	await expect(page.getByRole("heading", { name: "Вход в систему", exact: true })).toBeVisible();
	await page.getByLabel("Логин", { exact: true }).fill(fixture.users[actor].login);
	await page.getByLabel("Пароль", { exact: true }).fill(fixture.users[actor].password);
	const authenticated = apiResponse(page, "POST", "/api/auth");
	const notices = page.waitForResponse(response =>
	{
		const path = new URL(response.url()).pathname;
		return path === "/api/help/notices" || (path === "/api/batch" && response.request().postDataJSON().requests.includes("/api/help/notices"));
	});
	await page.getByRole("button", { name: "Войти", exact: true }).click();
	const response = await authenticated;
	expect(response.status()).toBe(200);
	expectJsonRequest(response.request(), { csrf: false });
	await expect(page.getByRole("heading", { name: "Мероприятия", exact: true })).toBeVisible();
	const noticeResponse = await notices;
	expect(noticeResponse.status()).toBe(200);
	const data = await noticeResponse.json();
	const noticeData = data.responses
		? data.responses[noticeResponse.request().postDataJSON().requests.indexOf("/api/help/notices")].data
		: data;
	if (noticeData.items.length)
	{
		const popup = page.getByRole("dialog", { name: "Важные изменения", exact: true });
		await expect(popup).toBeVisible();
		const acknowledged = apiResponse(page, "POST", "/api/help/notices/acknowledge");
		await popup.getByRole("button", { name: "Понятно", exact: true }).click();
		expect((await acknowledged).status()).toBe(200);
		await expect(popup).toBeHidden();
	}
	const cookies = await page.context().cookies(fixture.adminUrl);
	expect(cookies.some(cookie => cookie.httpOnly && cookie.secure), "Authenticated HTTPS session has a secure HttpOnly cookie").toBe(true);
}

export async function openEvent(page, fixture)
{
	await page.getByRole("link", { name: fixture.event.name, exact: true }).click();
	await expect(page).toHaveURL(`${fixture.adminUrl}/events/${fixture.event.id}`);
	await expect(page.getByRole("heading", { name: fixture.event.name, exact: true })).toBeVisible();
}
