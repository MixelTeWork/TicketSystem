import { useHasPermission } from "../../api/operations";
import { usePromoCodes, type PromoCodeData } from "../../api/promoCodes";
import { datetimeToString, parseUtcDate } from "../../utils/dates";
import displayError from "../../utils/displayError";
import useStateObj from "../../utils/useStateObj";
import EditPromoCodeForm from "../edit/EditPromoCodeForm";
import Icon from "../Icon";
import { DataTable, EmptyState, Section } from "../Page";
import Spinner from "../Spinner";

function promoStatus(promo: PromoCodeData)
{
	if (!promo.enabled) return "Отключён";
	if (promo.expiresAt !== null && parseUtcDate(promo.expiresAt).getTime() <= Date.now()) return "Истёк";
	if (promo.usage.remaining == 0) return "Лимит исчерпан";
	return "Действует";
}

export default function PromoCodes({ eventId }: { eventId: number | string })
{
	const codes = usePromoCodes(eventId);
	const canRead = useHasPermission("get_promo_codes");
	const canAdd = useHasPermission("add_promo_code");
	const canChange = useHasPermission("change_promo_code");
	const selected = useStateObj<{ promo: PromoCodeData | null } | null>(null);
	const promo = selected.v?.promo;

	function close()
	{
		selected.set(current => current === selected.v ? null : current);
	}

	async function reload()
	{
		if (!promo) return;
		const result = await codes.refetch();
		if (result.isSuccess)
		{
			const latest = result.data.find(row => row.id == promo.id);
			// A late response belongs only to the dialog that requested it.
			selected.set(current => current === selected.v ? (latest ? { promo: latest } : null) : current);
		}
	}

	if (!canRead) return null;
	return <Section title="Промокоды" framed={false} actions={<>
		<button type="button" className="button button_small button_icon" aria-label="Обновить промокоды" title="Обновить промокоды" disabled={codes.isFetching} onClick={() => void codes.refetch()}><Icon icon="refresh" /></button>
		{canAdd && <button type="button" className="button button_small" onClick={() => selected.set({ promo: null })}>＋ Добавить промокод</button>}
	</>}>
		{codes.isFetching && <Spinner />}{displayError(codes)}
		{codes.data && <DataTable><thead><tr><th>Код</th><th>Скидка</th><th>Статус</th><th>До (МСК)</th><th>Оплачено</th><th>В брони</th><th>Осталось / лимит</th>{canChange && <th />}</tr></thead><tbody>
			{codes.data.map(promo => <tr key={promo.id}>
				<td>{promo.code}</td><td>{promo.value}{promo.kind == "percent" ? "%" : " ₽ на билет"}</td><td>{promoStatus(promo)}</td><td>{promo.expiresAt === null ? "Бессрочно" : datetimeToString(parseUtcDate(promo.expiresAt), true)}</td><td>{promo.usage.paid}</td><td>{promo.usage.held}</td><td>{promo.usage.remaining} / {promo.maxUses}</td>
				{canChange && <td><button type="button" className="button button_small" aria-label={`Изменить промокод ${promo.code}`} onClick={() => selected.set({ promo })}>Изменить</button></td>}
			</tr>)}
			{codes.data.length == 0 && <tr><td colSpan={canChange ? 8 : 7}><EmptyState>Промокодов пока нет</EmptyState></td></tr>}
		</tbody></DataTable>}
		{promo !== undefined && (promo ? canChange && codes.data : canAdd) && <EditPromoCodeForm
			key={promo ? `${promo.id}:${promo.version}` : "new"}
			eventId={eventId} promoCode={promo} close={close} reload={reload}
			refreshing={codes.isFetching} refreshFailed={codes.isRefetchError}
		/>}
	</Section>;
}
