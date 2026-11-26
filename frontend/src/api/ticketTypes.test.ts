import { expect, test } from "vitest";
import { parseTicketCatalog, parseTicketType } from "./ticketTypes";
import { ticketTypeFixture } from "../test/fixtures";

test("accepts explicit zero and null limits without changing the DTO", () =>
{
	for (const quantity of [0, null])
	{
		const type = ticketTypeFixture({ quantity, price: 0 });
		expect(parseTicketType(type)).toBe(type);
	}
});
test("keeps the authoritative catalog without duplicating backend availability checks", () =>
{
	const variant = { ...ticketTypeFixture(), deleted: false, available: true };
	const catalog = { eventId: 7, categories: [{ id: 1, name: "Standard", variants: [variant] }] };
	expect(parseTicketCatalog(catalog)).toBe(catalog);
});
