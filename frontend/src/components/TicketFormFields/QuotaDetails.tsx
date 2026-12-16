export default function QuotaDetails({ details }: { details: unknown })
{
	const data = isQuotaDetails(details) ? details : null;
	return data && <p>Лимит: {data.quantity} · Выдано: {data.issuedCount} · Забронировано: {data.reservedCount} · Осталось: {data.remaining}</p>;
}

interface TicketLimitDetails { quantity: number; issuedCount: number; reservedCount: number; remaining: number; }
function isQuotaDetails(value: unknown): value is TicketLimitDetails
{
	return typeof value == "object" && value !== null
		&& "quantity" in value && typeof value.quantity == "number"
		&& "issuedCount" in value && typeof value.issuedCount == "number"
		&& "reservedCount" in value && typeof value.reservedCount == "number"
		&& "remaining" in value && typeof value.remaining == "number";
}
