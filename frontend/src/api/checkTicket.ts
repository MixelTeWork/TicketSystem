import { useQueryClient } from "@tanstack/react-query";
import { useSessionMutation } from "../utils/useSessionMutation";
import { getSessionVersion } from "./session";
import { ApiError } from "./dataTypes";
import { parseEventResponse, queryKeyScanner } from "./events";
import { parseTicketResponse, parseCheckinResponse, updateTicketCache, type CheckTicketResult, type ResponseCheckTicket } from "./tickets";
import { fetchJsonPost } from "../utils/fetch";


export default function useMutationCheckTicket(onSuccess?: (res: CheckTicketResult) => void, onError?: (msg: string) => void, operation: "entry" | "merch" = "entry")
{
	const client = useQueryClient();
	const mutation = useSessionMutation({
		mutationFn: async (ticketData: TicketData) =>
		{
			const apiResult = await fetchJsonPost<ResponseCheckTicket>(operation == "merch" ? "/api/issue_merch" : "/api/check_ticket", ticketData);
			const result = parseCheckTicketResponse(apiResult, operation);
			return result;
		},
		onSuccess: async (result, _variables, version) =>
		{
			if (result.ticket) await updateTicketCache(client, result.ticket);
			if (version == getSessionVersion(client)) onSuccess?.(result);
		},
		onError: async (error, variables) =>
		{
			onError?.(error instanceof ApiError ? error.message : "Произошла ошибка");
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
}

export function parseCheckTicketResponse(response: ResponseCheckTicket, expectedOperation?: "entry" | "merch"): CheckTicketResult
{
	if (expectedOperation && response.operation != expectedOperation)
		throw new ApiError("Получен ответ другой операции сканера");
	// The backend owns scan outcomes; this boundary only converts timestamp types.
	return {
		...response,
		ticket: response.ticket === null ? null : parseTicketResponse(response.ticket),
		event: response.event === null ? null : parseEventResponse(response.event),
		checkin: response.checkin === null ? null : parseCheckinResponse(response.checkin),
	} as CheckTicketResult;
}
