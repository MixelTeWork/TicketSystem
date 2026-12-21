import { ApiError, type ResponseMsg } from "../api/dataTypes";
import getCookie from "./getCookies";

function csrfHeaders(method: string): Record<string, string>
{
	const token = typeof document == "undefined" ? undefined : getCookie("csrf_access_token");
	return method != "GET" && token ? { "X-CSRF-TOKEN": token } : {};
}

async function fetchWithJson(method: "GET" | "POST" | "DELETE", input: RequestInfo | URL, body?: unknown, signal?: AbortSignal)
{
	const bodyContent = body === undefined ? undefined : JSON.stringify(body);
	const res = await fetch(input, {
		method,
		headers: { ...(!bodyContent ? {} : { "Content-Type": "application/json" }), ...csrfHeaders(method) },
		body: bodyContent,
		signal,
	});
	// The Timeweb wrapper identifies the environment even on the first anonymous 401.
	if (input === "/api/user" && res.headers.get("X-TicketSystem-Stage") === "1")
		document.documentElement.dataset.ticketStage = "1";
	if (!res.ok) throw await responseError(res);
	return res;
}

async function responseError(res: Response)
{
	const data = await res.json().catch(() => null) as ResponseMsg | null;
	return apiError(res.status, data);
}

function apiError(status: number, data: ResponseMsg | null)
{
	return new ApiError(
		typeof data?.msg == "string" && data.msg ? data.msg : `Ошибка API (${status})`,
		status,
		typeof data?.code == "string" ? data.code : undefined,
		data?.details,
	);
}

export function fetchGet(input: RequestInfo | URL, signal?: AbortSignal)
{
	return fetchWithJson("GET", input, undefined, signal);
}

export function fetchPost(input: RequestInfo | URL, body?: unknown)
{
	return fetchWithJson("POST", input, body);
}

export function fetchDelete(input: RequestInfo | URL, body?: unknown)
{
	return fetchWithJson("DELETE", input, body);
}

async function fetchJson<T>(method: "GET" | "POST" | "DELETE", input: RequestInfo | URL, body?: unknown, signal?: AbortSignal)
{
	const res = await fetchWithJson(method, input, body, signal);
	const data = await res.json();
	return data as T;
}

export function fetchJsonGet<T>(input: RequestInfo | URL, signal?: AbortSignal, options?: { batch?: boolean })
{
	if (options?.batch && typeof input == "string" && input.startsWith("/api/"))
		return enqueueRead<T>(input, signal);
	return fetchJson<T>("GET", input, undefined, signal);
}

export function fetchJsonPost<T>(input: RequestInfo | URL, body?: unknown, signal?: AbortSignal)
{
	return fetchJson<T>("POST", input, body, signal);
}

export async function fetchPostForm<T>(input: RequestInfo | URL, body: FormData)
{
	const res = await fetch(input, {
		method: "POST",
		headers: csrfHeaders("POST"),
		body,
	});
	if (!res.ok) throw await responseError(res);
	const data = await res.json();
	return data as T;
}


function enqueueRead<T>(path: string, signal?: AbortSignal): Promise<T>
{
	if (signal?.aborted) return Promise.reject(signal.reason);
	return new Promise<T>((resolve, reject) =>
	{
		const abort = () => reject(signal?.reason);
		signal?.addEventListener("abort", abort, { once: true });
		if (pending.length == 0) queueMicrotask(flushReads);
		pending.push({
			path, signal,
			resolve: data => { signal?.removeEventListener("abort", abort); resolve(data as T); },
			reject: error => { signal?.removeEventListener("abort", abort); reject(error); },
		});
	});
}

interface PendingRead
{
	path: string;
	signal?: AbortSignal;
	resolve: (data: unknown) => void;
	reject: (error: unknown) => void;
}

interface BatchItem { status: number; data: unknown; }

let pending: PendingRead[] = [];

function flushReads()
{
	const reads = pending.filter(read => !read.signal?.aborted);
	pending = [];
	for (let i = 0; i < reads.length; i += 10)
		void sendReads(reads.slice(i, i + 10));
}

function singleRead(read: PendingRead)
{
	if (!read.signal?.aborted)
		void fetchJson("GET", read.path, undefined, read.signal).then(read.resolve, read.reject);
}

async function sendReads(reads: PendingRead[])
{
	if (reads.length == 1) return singleRead(reads[0]);
	const controller = new AbortController();
	const checkAborted = () =>
	{
		if (reads.every(read => read.signal?.aborted)) controller.abort();
	};
	for (const read of reads) read.signal?.addEventListener("abort", checkAborted);
	try
	{
		const body = { requests: reads.map(read => read.path) };
		const { responses } = await fetchJson<{ responses: BatchItem[] }>("POST", "/api/batch", body, controller.signal);
		if (!Array.isArray(responses) || responses.length != reads.length ||
			responses.some(item => !item || !Number.isInteger(item.status) || !("data" in item)))
			throw new ApiError("Некорректный ответ API");
		responses.forEach(({ status, data }, i) =>
		{
			if (status >= 200 && status < 300) reads[i].resolve(data);
			else if (status == 413 && (data as ResponseMsg | null)?.code == "batch_response_too_large") singleRead(reads[i]);
			else reads[i].reject(apiError(status, data as ResponseMsg | null));
		});
	}
	catch (error)
	{
		// A tab opened before a rollback can still talk to the individual endpoints.
		if (error instanceof ApiError && (error.status == 404 || error.status == 405)) reads.forEach(singleRead);
		else for (const read of reads) read.reject(error);
	}
	finally
	{
		for (const read of reads) read.signal?.removeEventListener("abort", checkAborted);
	}
}