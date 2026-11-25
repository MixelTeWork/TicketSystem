import type { EventData } from "../../api/events";
import { ApiError } from "../../api/dataTypes";
import type { Ticket } from "../../api/tickets";
import { useTicketType } from "../../api/ticketTypes";
import displayError from "../../utils/displayError";
import useStateObj from "../../utils/useStateObj";
import Popup from "../Popup";
import Spinner from "../Spinner";
import TicketViewer from "../TicketEditor/viewer";
import ViewTicketSimple from "./simple";
import PurchaseDetails from "./PurchaseDetails";

export default function ViewTicket({ ticket, event, close }: ViewTicketProps)
{
	const ttype = useTicketType(ticket?.typeId || -1, { enabled: !ticket?.typeDeleted });
	const standardTicket = useStateObj<number | null>(null);
	const purchase = ticket?.onlinePurchase ? <PurchaseDetails key={ticket.id} ticketId={ticket.id} /> : null;

	if (ticket && (ticket.typeDeleted || standardTicket.v == ticket.id || (ttype.error instanceof ApiError && ttype.error.status == 404) || (ttype.data && (!ttype.data.imageId || !ttype.data.pattern))))
		return <ViewTicketSimple ticket={ticket} event={event} close={close} withoutDesign>{purchase}</ViewTicketSimple>;

	return <Popup open={!!ticket} close={close} title="Просмотр билета">
		{ttype.isLoading && <Spinner />}
		{displayError(ttype)}
		{ticket && ttype.data?.imageId && <TicketViewer ticket={ticket} />}
		{ticket && ttype.data?.imageId && <button type="button" className="button button_small" onClick={() => standardTicket.set(ticket.id)}>Показать билет с QR-кодом</button>}
		{purchase}
	</Popup>;
}

interface ViewTicketProps
{
	event: EventData | undefined,
	ticket: Ticket | null,
	close: () => void,
}
