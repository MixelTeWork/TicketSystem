import { useQueryClient } from "@tanstack/react-query";
import { useSessionMutation } from "../utils/useSessionMutation";
import { getSessionVersion } from "./session";
import { ApiError } from "./dataTypes";
import { queryKeyScanner } from "./events";
import { parseTicketResponse, parseCheckinResponse, updateTicketCache, type CheckTicketResult, type ResponseCheckTicket } from "./tickets";
import { fetchJsonPost } from "../utils/fetch";


export default function useMutationCheckTicket(onSuccess?: (res: CheckTicketResult) => void, onError?: (msg: string) => void, operation: "entry" | "merch" = "entry")
{
	const client = useQueryClient();
	const mutation = useSessionMutation({
		retry: false,
		networkMode: "always",
		mutationFn: async (ticketData: TicketData) =>
		{
			const controller = new AbortController();
			const timeout = setTimeout(() => controller.abort(), 15000);
			try
			{
				const path = operation == "merch" ? "/api/issue_merch" : "/api/check_ticket";
				const apiResult = await fetchJsonPost<ResponseCheckTicket>(path, ticketData, controller.signal);
				return parseCheckTicketResponse(apiResult, operation);
			}
			finally
			{
				clearTimeout(timeout);
			}
		},
		onSuccess: async (result, _variables, version) =>
		{
			if (result.ticket) await updateTicketCache(client, result.ticket);
			if (version == getSessionVersion(client)) onSuccess?.(result);
		},
		onError: async (error, variables) =>
		{
			if (!(error instanceof ApiError) || !error.status || error.status >= 500 || error.status == 408)
			{
				onError?.("Результат проверки неизвестен. Повторите запрос для этого билета.");
				return;
			}
			onError?.(error.message);
			if (error instanceof ApiError && error.status == 403)
				await client.invalidateQueries({ queryKey: queryKeyScanner(variables.eventId), exact: true });
			mutation.reset();
		},
	});
	return mutation;
}

interface TicketData
{
	code: string,
	eventId: number,
	requestId: string,
}

export function parseCheckTicketResponse(response: ResponseCheckTicket, expectedOperation?: "entry" | "merch"): CheckTicketResult
{
	if (expectedOperation && response.operation != expectedOperation)
		throw new ApiError("Получен ответ другой операции сканера");
	// The backend owns scan outcomes; this boundary only converts timestamp types.
	return {
		...response,
		ticket: response.ticket === null ? null : parseTicketResponse(response.ticket),
		event: response.event,
		checkin: response.checkin === null ? null : parseCheckinResponse(response.checkin),
	} as CheckTicketResult;
}
