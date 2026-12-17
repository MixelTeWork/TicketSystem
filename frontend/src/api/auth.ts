import { useQueryClient } from "@tanstack/react-query";
import { ApiError } from "./dataTypes";
import { type User, type UserData, createEmptyUser } from "./user";
import { getSessionVersion, notifyLoginChange, setSessionUser } from "./session";
import { fetchJsonPost, fetchPost } from "../utils/fetch";
import { useSessionMutation } from "../utils/useSessionMutation";

function useLoginChange<T>(request: (data: T) => Promise<User>, onError?: (error: Error) => void)
{
	const client = useQueryClient();
	return useSessionMutation<User, T>({
		mutationFn: async data =>
		{
			const version = getSessionVersion(client);
			const user = await request(data);
			notifyLoginChange(client, version);
			return user;
		},
		onSuccess: user => setSessionUser(client, user),
		onError,
	});
}

interface AuthData { login: string; password: string; }
export function useMutationAuth(onError?: (msg: string) => void)
{
	return useLoginChange<AuthData>(
		async data => ({ ...await fetchJsonPost<UserData>("/api/auth", data), auth: true }),
		error => onError?.(error instanceof ApiError ? error.message : "Произошла ошибка, попробуйте ещё раз"),
	);
}

export function useMutationLogout()
{
	return useLoginChange<void>(async () =>
	{
		await fetchPost("/api/logout");
		return createEmptyUser();
	});
}

export function useMutationChangePassword()
{
	return useLoginChange<{ password: string }>(async data =>
	{
		await fetchPost("/api/user/change_password", data);
		return createEmptyUser();
	});
}
