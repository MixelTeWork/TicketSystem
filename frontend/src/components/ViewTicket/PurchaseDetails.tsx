import { useTicketPurchase } from "../../api/ticketPurchases";
import displayError from "../../utils/displayError";
import Spinner from "../Spinner";
import styles from "./styles.module.css";

export default function PurchaseDetails({ ticketId }: { ticketId: number })
{
	const purchase = useTicketPurchase(ticketId);
	return <div className={styles.purchase}>
		<h4>Онлайн-покупка</h4>
		{purchase.isFetching && <Spinner />}
		{displayError(purchase)}
		{purchase.isError && <button type="button" className="button button_small" onClick={() => void purchase.refetch()}>Повторить загрузку покупки</button>}
		{purchase.data && <dl>
			<dt>Заказ</dt><dd>{purchase.data.orderRef}</dd>
			<dt>Email покупателя</dt><dd>{purchase.data.buyerEmail}</dd>
			<dt>Платёжный идентификатор</dt><dd>{purchase.data.bankOrderId}</dd>
			<dt>Позиция в платеже</dt><dd>{purchase.data.bankPosition}</dd>
			<dt>Оплачено</dt><dd>{purchase.data.finalPrice} ₽</dd>
			{purchase.data.discountAmount > 0 && <>
				<dt>Куплен со скидкой</dt><dd>{purchase.data.discountAmount} ₽ от {purchase.data.basePrice} ₽</dd>
				{purchase.data.promoCode && <><dt>Промокод покупки</dt><dd>{purchase.data.promoCode}</dd></>}
			</>}
		</dl>}
	</div>;
}
