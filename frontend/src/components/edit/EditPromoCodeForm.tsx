import { useMutationCreatePromoCode, useMutationUpdatePromoCode, type PromoCodeData } from "../../api/promoCodes";
import { ApiError } from "../../api/dataTypes";
import { moscowDateTimeInput, parseMoscowDateTimeInput, parseUtcDate } from "../../utils/dates";
import displayError from "../../utils/displayError";
import useStateObj from "../../utils/useStateObj";
import { Form, FormField } from "../Form";
import Popup from "../Popup";
import Spinner from "../Spinner";

export default function EditPromoCodeForm({ eventId, promoCode, close, reload, refreshing, refreshFailed }: EditPromoCodeFormProps)
{
	const values = useStateObj(() => ({
		code: promoCode?.code ?? "",
		kind: promoCode?.kind ?? "percent",
		value: String(promoCode?.value ?? ""),
		maxUses: String(promoCode?.maxUses ?? ""),
		expiresAt: promoCode?.expiresAt ? moscowDateTimeInput(parseUtcDate(promoCode.expiresAt)) : "",
		perpetual: promoCode?.expiresAt === null,
		enabled: promoCode?.enabled ?? true,
	}));
	const create = useMutationCreatePromoCode(eventId, close);
	const update = useMutationUpdatePromoCode(eventId, promoCode?.id ?? -1, close);
	const mutation = promoCode ? update : create;
	const busy = mutation.isPending;
	const outdated = mutation.error instanceof ApiError && mutation.error.code == "promo_outdated";
	function change(patch: Partial<typeof values.v>)
	{
		values.set(previous => ({ ...previous, ...patch }));
	}
	return <Popup open close={close} title={promoCode ? "Изменение промокода" : "Новый промокод"}>
		{displayError(mutation)}{busy && <Spinner />}
		{outdated && refreshFailed && !refreshing && <p role="alert">Не удалось загрузить актуальные условия. Повторите попытку.</p>}
		{outdated && <button className="button" type="button" disabled={refreshing} onClick={reload}>Загрузить актуальные условия вместо черновика</button>}
		<Form disabled={busy || outdated} onSubmit={() =>
		{
			const data = { code: values.v.code, kind: values.v.kind, value: Number(values.v.value), maxUses: Number(values.v.maxUses), expiresAt: values.v.perpetual ? null : parseMoscowDateTimeInput(values.v.expiresAt).toISOString() };
			if (promoCode) update.mutate({ ...data, enabled: values.v.enabled, version: promoCode.version });
			else create.mutate(data);
		}}>
			<fieldset disabled={busy || (outdated && refreshing)} style={{ display: "contents" }}>
				<FormField label="Промокод"><input type="text" required maxLength={64} value={values.v.code} onChange={e => change({ code: e.target.value })} /></FormField>
				<FormField label="Вид скидки"><select value={values.v.kind} onChange={e => change({ kind: e.target.value == "fixed" ? "fixed" : "percent" })}><option value="percent">Процент</option><option value="fixed">Фиксированная сумма</option></select></FormField>
				<FormField label={values.v.kind == "percent" ? "Скидка, %" : "Скидка, ₽ на каждый билет"}><input type="number" required min={1} max={values.v.kind == "percent" ? 100 : 2147483647} step={1} value={values.v.value} onChange={e => change({ value: e.target.value })} /></FormField>
				<FormField label="Лимит билетов"><input aria-label="Лимит билетов" type="number" required min={0} max={2147483647} step={1} value={values.v.maxUses} onChange={e => change({ maxUses: e.target.value })} /><small className="muted">0 — лимит исчерпан.</small></FormField>
				<label className="check-label"><input type="checkbox" checked={values.v.perpetual} onChange={e => change({ perpetual: e.target.checked })} /><span>Без ограничения срока</span></label>
				{!values.v.perpetual && <FormField label="Действует до (МСК)"><input type="datetime-local" required step={1} min="1000-01-01T03:00:00" max="9999-12-31T23:59:59" value={values.v.expiresAt} onChange={e => change({ expiresAt: e.target.value })} /></FormField>}
				{promoCode && <label className="check-label"><input type="checkbox" checked={values.v.enabled} onChange={e => change({ enabled: e.target.checked })} /><span>Включён</span></label>}
			</fieldset>
			<div className="form-actions"><button type="button" className="button" onClick={close}>Отмена</button><button type="submit" className="button button_primary" disabled={busy || outdated}>Сохранить</button></div>
		</Form>
	</Popup>;
}

interface EditPromoCodeFormProps
{
	eventId: number | string;
	promoCode: PromoCodeData | null;
	reload: () => void;
	refreshing: boolean;
	refreshFailed: boolean;
	close: () => void;
}
