import { focusManager, type QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { afterEach, expect, test, vi } from "vitest";
import { useMutationAuth, useMutationChangePassword, useMutationLogout } from "./auth";
import { useHelpNotices } from "./help";
import useUser, { createEmptyUser, type User, type UserData } from "./user";
import { createQueryClient } from "./queryClient";
import { getSessionVersion, setSessionUser, useRefreshSession, useSessionVersion } from "./session";
import { useMutationNewStaff } from "./staff";
import { SessionChangedError, useSessionMutation } from "../utils/useSessionMutation";

const clients: QueryClient[] = [];
function setup()
{
	const client = createQueryClient({ queries: { retry: false } });
	clients.push(client);
	client.setQueryData(["user"], { ...createEmptyUser(), auth: true, id: 1 });
	client.setQueryData(["tickets", "7"], [{ id: 1 }]);
	client.setQueryData(["staff"], [{ id: 2, password: "secret" }]);
	const wrapper = ({ children }: { children: ReactNode }) => createElement(QueryClientProvider, { client }, children);
	return { client, wrapper };
}
afterEach(() =>
{
	cleanup();
	clients.splice(0).forEach(client => client.clear());
	vi.unstubAllGlobals();
	vi.restoreAllMocks();
});

test("signing in cancels old requests and removes data from the previous session", async () =>
{
	const { client, wrapper } = setup();
	let oldSignal: AbortSignal | undefined;
	const pending = client.fetchQuery({ queryKey: ["events"], queryFn: ({ signal }) =>
	{
		oldSignal = signal;
		return new Promise(() => {});
	} }).catch(() => undefined);
	const user = { id: 3, name: "Other", login: "other", roles: ["manager"], operations: [] } satisfies UserData;
	vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify(user))));
	const { result } = renderHook(() => useMutationAuth(), { wrapper });
	await act(async () => { await result.current.mutateAsync({ login: "other", password: "password" }); });
	await pending;
	expect(oldSignal?.aborted).toBe(true);
	expect(client.getQueryData(["user"])).toEqual({ ...user, auth: true });
	expect(client.getQueryCache().getAll().map(query => query.queryKey)).toEqual([["user"]]);
});

test("logout clears private data and marks the user signed out", async () =>
{
	const { client, wrapper } = setup();
	vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(null, { status: 204 })));
	const { result } = renderHook(() => useMutationLogout(), { wrapper });
	await act(async () => { await result.current.mutateAsync(); });
	expect(client.getQueryData(["user"])).toEqual(createEmptyUser());
	expect(client.getQueryData(["staff"])).toBeUndefined();
	expect(client.getQueryData(["tickets", "7"])).toBeUndefined();
});

test.each(["sign-in", "permissions"])("an unmounted old-session mutation cannot insert staff or their password after %s changes", async change =>
{
	const { client, wrapper } = setup();
	let release!: (response: Response) => void;
	vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>(resolve => { release = resolve; })));
	const onSuccess = vi.fn();
	const { result, unmount } = renderHook(() => useMutationNewStaff(onSuccess), { wrapper });
	let pending!: Promise<unknown>;
	act(() => { pending = result.current.mutateAsync({ name: "Old staff", login: "old" }).catch(error => error); });
	await waitFor(() => expect(release).toBeTypeOf("function"));
	unmount();
	const user = { ...createEmptyUser(), auth: true, id: change == "sign-in" ? 3 : 1, roles: ["Билетёр"] };
	await act(async () =>
	{
		if (change == "sign-in") await setSessionUser(client, user);
		else client.setQueryData(["user"], user);
	});
	client.setQueryData(["staff"], []);
	await act(async () =>
	{
		release(new Response(JSON.stringify({ id: 9, name: "Old staff", password: "private", roles: [], operations: [] })));
		expect(await pending).toBeInstanceOf(SessionChangedError);
	});
	expect(onSuccess).not.toHaveBeenCalled();
	expect(client.getQueryData(["staff"])).toEqual([]);
	expect(client.getQueryData(["user"])).toEqual(user);
	expect(client.getMutationCache().getAll()).toEqual([]);
});

test("changing the password ends the session and notifies other tabs", async () =>
{
	const { client, wrapper } = setup();
	const storage = vi.spyOn(Storage.prototype, "setItem");
	vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(null, { status: 204 })));
	const { result } = renderHook(() => useMutationChangePassword(), { wrapper });
	await act(async () => { await result.current.mutateAsync({ password: "changed" }); });
	expect(client.getQueryData(["user"])).toEqual(createEmptyUser());
	expect(client.getQueryData(["staff"])).toBeUndefined();
	expect(storage).toHaveBeenCalledWith("ticketsystem-login-change", expect.any(String));
});

test.each(["login", "logout"])("a delayed %s rechecks the shared cookie instead of restoring stale identity", async action =>
{
	const { client, wrapper } = setup();
	let release!: (response: Response) => void;
	const user = { ...createEmptyUser(), auth: true, id: 3 };
	const fetch = vi.fn().mockImplementationOnce(() => new Promise<Response>(resolve => { release = resolve; }))
		.mockResolvedValue(new Response(JSON.stringify(user)));
	const storage = vi.spyOn(Storage.prototype, "setItem");
	vi.stubGlobal("fetch", fetch);
	const { result } = renderHook(() => ({ login: useMutationAuth(), logout: useMutationLogout(), user: useUser() }), { wrapper });
	let pending!: Promise<unknown>;
	act(() =>
	{
		const { login, logout } = result.current;
		pending = (action == "login" ? login.mutateAsync({ login: "old", password: "test" }) : logout.mutateAsync()).catch(error => error);
	});
	await waitFor(() => expect(release).toBeTypeOf("function"));
	await act(async () => { await setSessionUser(client, user); });
	await act(async () =>
	{
		release(action == "login" ? new Response(JSON.stringify({ ...user, id: 4 })) : new Response(null, { status: 204 }));
		expect(await pending).toBeInstanceOf(SessionChangedError);
	});
	await waitFor(() => expect(result.current.user.data).toEqual(user));
	expect(fetch).toHaveBeenLastCalledWith("/api/user", expect.anything());
	expect(storage).toHaveBeenCalledWith("ticketsystem-login-change", expect.any(String));
});

test.each(["mutate", "mutateAsync"] as const)("%s captures the session before asynchronous mutation setup", async method =>
{
	const { client, wrapper } = setup();
	const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ id: 9, password: "private" })));
	vi.stubGlobal("fetch", fetchMock);
	const onSuccess = vi.fn();
	const onError = vi.fn();
	const { result } = renderHook(() => useMutationNewStaff(onSuccess), { wrapper });
	let pending: Promise<unknown> | undefined;
	const user = { ...createEmptyUser(), auth: true, id: 3 };
	await act(async () =>
	{
		const data = { name: "Old staff", login: "old" };
		if (method == "mutateAsync") pending = result.current.mutateAsync(data, { onSuccess, onError }).catch(error => error);
		else result.current.mutate(data, { onSuccess, onError });
		await setSessionUser(client, user);
	});
	await waitFor(() => expect(result.current.isError).toBe(true));
	if (pending) expect(await pending).toBeInstanceOf(SessionChangedError);
	expect(fetchMock).not.toHaveBeenCalled();
	expect(onSuccess).not.toHaveBeenCalled();
	expect(onError).not.toHaveBeenCalled();
	expect(client.getQueryData(["staff"])).toBeUndefined();
	expect(client.getQueryData(["user"])).toEqual(user);
});

test("queued operations keep their original session and do not run after sign-in changes", async () =>
{
	const { client, wrapper } = setup();
	let finish!: (result: string) => void;
	const request = vi.fn((value: string) => new Promise<string>(resolve => { finish = () => resolve(value); }));
	const { result } = renderHook(() => useSessionMutation({ scope: { id: "serial" }, mutationFn: request }), { wrapper });
	let first!: Promise<unknown>;
	let second!: Promise<unknown>;
	act(() => { first = result.current.mutateAsync("first").catch(error => error); });
	await waitFor(() => expect(request).toHaveBeenCalledOnce());
	act(() => { second = result.current.mutateAsync("second").catch(error => error); });
	await waitFor(() => expect(result.current.isPaused).toBe(true));
	await act(async () =>
	{
		await setSessionUser(client, { ...createEmptyUser(), auth: true, id: 3 });
		finish("first");
		expect(await first).toBeInstanceOf(SessionChangedError);
		expect(await second).toBeInstanceOf(SessionChangedError);
	});
	expect(request).toHaveBeenCalledOnce();
});

test("local callbacks receive the original variables and mutation result", async () =>
{
	const { wrapper } = setup();
	const onSuccess = vi.fn();
	const onSettled = vi.fn();
	const { result } = renderHook(() => useSessionMutation({ mutationFn: async (value: string) => value.toUpperCase() }), { wrapper });
	await act(async () => { await result.current.mutateAsync("hello", { onSuccess, onSettled }); });
	await waitFor(() => expect(result.current.variables).toBe("hello"));
	expect(result.current.data).toBe("HELLO");
	expect(onSuccess).toHaveBeenCalledWith("HELLO", "hello", 0, expect.any(Object));
	expect(onSettled).toHaveBeenCalledWith("HELLO", null, "hello", 0, expect.any(Object));
});

test.each([
	{ roles: ["Билетёр"] },
	{ operations: ["scan_tickets"] },
	{ id: 2 },
	{ auth: false },
])("a user access change clears every private cache without mounting help: %j", async change =>
{
	const { client, wrapper } = setup();
	client.setQueryData(["help", 0, "catalog"], { private: "organizer text" });
	const { result } = renderHook(() => useSessionMutation<string, void>({ mutationFn: async () => "private result" }), { wrapper });
	await act(() => result.current.mutateAsync());
	const version = getSessionVersion(client);
	const user = client.getQueryData<User>(["user"])!;
	act(() => { client.setQueryData(["user"], { ...user, ...change }); });
	expect(getSessionVersion(client)).toBe(version + 1);
	expect(client.getQueryCache().getAll().map(query => query.queryKey)).toEqual([["user"]]);
	expect(client.getMutationCache().getAll()).toEqual([]);
});

test("profile changes and permission ordering preserve the current session and data", () =>
{
	const { client, wrapper } = setup();
	const user = { ...createEmptyUser(), auth: true, id: 1, roles: ["Организатор", "Билетёр"], operations: ["scan_tickets", "page_events"] };
	client.setQueryData(["user"], user);
	client.setQueryData(["staff"], [{ id: 2 }]);
	const { result } = renderHook(() => useSessionVersion(), { wrapper });
	const version = result.current;
	act(() => { client.setQueryData(["user"], { ...user, name: "Renamed", login: "renamed", roles: [...user.roles].reverse(), operations: [...user.operations].reverse() }); });
	expect(result.current).toBe(version);
	expect(client.getQueryData(["staff"])).toEqual([{ id: 2 }]);
});

test("signing in again with identical user data still updates the mounted session version once", async () =>
{
	const { client, wrapper } = setup();
	const { result } = renderHook(() => useSessionVersion(), { wrapper });
	const version = result.current;
	const user = client.getQueryData<User>(["user"])!;
	await act(() => setSessionUser(client, user));
	await waitFor(() => expect(result.current).toBe(version + 1));
});

test("late cancellation completion cannot clear data from a newer session", async () =>
{
	const { client } = setup();
	const cancellations: (() => void)[] = [];
	vi.spyOn(client, "cancelQueries").mockImplementation(() => new Promise<void>(resolve => { cancellations.push(resolve); }));
	const user = client.getQueryData<User>(["user"])!;
	const first = setSessionUser(client, { ...user, id: 2 });
	const second = setSessionUser(client, { ...user, id: 3 });
	client.setQueryData(["staff"], [{ id: 4 }]);
	client.setQueryData(["help", 2, "catalog"], { articles: [] });
	cancellations[1]();
	await second;
	cancellations[0]();
	await first;
	expect(client.getQueryData(["user"])).toMatchObject({ id: 3 });
	expect(client.getQueryData(["staff"])).toEqual([{ id: 4 }]);
	expect(client.getQueryData(["help", 2, "catalog"])).toEqual({ articles: [] });
});

test("window and tab focus reuse the current user and notices, even after a minute", async () =>
{
	const { client, wrapper } = setup();
	const updatedAt = Date.now() - 61_000;
	const notices = ["help", getSessionVersion(client), "notices"];
	client.setQueryData(notices, { items: [] }, { updatedAt });
	const fetch = vi.fn();
	vi.stubGlobal("fetch", fetch);
	renderHook(() => { useRefreshSession("/events"); return useHelpNotices(true); }, { wrapper });
	client.setQueryData(["user"], client.getQueryData(["user"]), { updatedAt });
	await act(async () =>
	{
		window.dispatchEvent(new Event("focus"));
		focusManager.setFocused(false);
		focusManager.setFocused(true);
		focusManager.setFocused(undefined);
	});
	expect(fetch).not.toHaveBeenCalled();
	expect(client.getQueryState(notices)?.isInvalidated).toBe(false);
});

test("a login in another tab clears private data and refreshes the session", async () =>
{
	const { client, wrapper } = setup();
	const user = { ...createEmptyUser(), id: 2, auth: true };
	const fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify(user)));
	vi.stubGlobal("fetch", fetch);
	const hook = renderHook(() => { useRefreshSession("/events"); return useUser(); }, { wrapper });
	await act(async () => { window.dispatchEvent(new StorageEvent("storage", { key: "help-notice-deferred:1" })); });
	expect(fetch).not.toHaveBeenCalled();
	await act(async () => { window.dispatchEvent(new StorageEvent("storage", { key: "ticketsystem-login-change" })); });
	await waitFor(() => expect(hook.result.current.data?.id).toBe(2));
	expect(fetch).toHaveBeenCalledTimes(1);
	expect(client.getQueryData(["staff"])).toBeUndefined();
});

test("navigation shares a fresh session and later detects a change of permissions", async () =>
{
	const { client, wrapper } = setup();
	let user = client.getQueryData<User>(["user"])!;
	let userSignal: AbortSignal | undefined;
	const fetch = vi.fn().mockImplementation((_url: string, options: RequestInit) =>
	{
		userSignal = options.signal as AbortSignal;
		return Promise.resolve(new Response(JSON.stringify(user)));
	});
	vi.stubGlobal("fetch", fetch);
	const hook = renderHook(({ path }) => { useRefreshSession(path); return useUser(); }, { wrapper, initialProps: { path: "/staff" } });
	await waitFor(() => expect(hook.result.current.isFetching).toBe(false));
	hook.rerender({ path: "/events" });
	expect(fetch).not.toHaveBeenCalled();
	let privateSignal: AbortSignal | undefined;
	const pending = client.fetchQuery({ queryKey: ["events"], queryFn: ({ signal }) =>
	{
		privateSignal = signal;
		return new Promise(() => {});
	} }).catch(() => undefined);
	user = { ...user, operations: ["scan_tickets"] };
	client.setQueryData(["user"], client.getQueryData(["user"]), { updatedAt: Date.now() - 61_000 });
	hook.rerender({ path: "/tickets" });
	await waitFor(() => expect(hook.result.current.data?.operations).toEqual(["scan_tickets"]));
	await pending;
	expect(hook.result.current.isSuccess).toBe(true);
	expect(userSignal?.aborted).toBe(false);
	expect(privateSignal?.aborted).toBe(true);
	expect(client.getQueryData(["staff"])).toBeUndefined();
	client.setQueryData(["tickets", "7"], [{ id: 99 }]);
	client.setQueryData(["user"], user, { updatedAt: Date.now() - 61_000 });
	user = { ...user, roles: ["Билетёр"] };
	hook.rerender({ path: "/scanner" });
	await waitFor(() => expect(hook.result.current.data?.roles).toEqual(["Билетёр"]));
	expect(fetch).toHaveBeenCalledTimes(2);
	expect(client.getQueryData(["tickets", "7"])).toBeUndefined();
});
