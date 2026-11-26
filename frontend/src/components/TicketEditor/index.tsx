import { useEffect, useMemo, useRef, useSyncExternalStore } from "react";
import { useFonts } from "../../api/fonts";
import { getTicketPreview, useMutationUpdateTicketType, useTicketType, type TicketPreview } from "../../api/ticketTypes";
import displayError from "../../utils/displayError";
import useStateBool from "../../utils/useStateBool";
import { useStateObjNull } from "../../utils/useStateObj";
import Icon from "../Icon";
import Popup, { type PopupProps } from "../Popup";
import Spinner from "../Spinner";
import { TicketEditor } from "./editor";
import { Inspector } from "./inspector";
import styles from "./styles.module.css";
import type { FontTypes } from "./types";

export default function TicketTypeEditor({ typeId, eventId, open, close }: EditTicketTypeFormProps)
{
	const editor = useEditor();
	const mutation = useMutationUpdateTicketType(typeId);
	const ttype = useTicketType(typeId);
	const fonts = useFonts();
	const refCanvas = useRef<HTMLCanvasElement>(null);
	const imageSelection = useStateBool(false);
	const isNewImage = useStateBool(false);
	const noImage = ttype.data?.imageId == null;
	const needsImage = ttype.isSuccess && noImage && !isNewImage.v;
	const saving = useStateBool(false);
	const saveError = useStateObjNull<unknown>();
	const preview = useStateObjNull<TicketPreview>();
	const previewLoading = useStateBool(false);
	const previewRequest = useRef<AbortController | null>(null);
	const savingRef = useRef(false);
	const initializedFor = useRef<number | null>(null);
	const resourceError = useSyncExternalStore(editor.subscribeDraw, () => editor.error);
	const { reset } = mutation;
	const tryClose = close ? () => { if (!savingRef.current) close(); } : undefined;

	function closePreview()
	{
		previewRequest.current?.abort();
		previewRequest.current = null;
		preview.setNull();
		previewLoading.setF();
	}

	async function showPreview(savedTypeId: number)
	{
		previewRequest.current?.abort();
		const controller = new AbortController();
		previewRequest.current = controller;
		preview.setNull();
		previewLoading.setT();
		const timeout = window.setTimeout(() => controller.abort(), 20000);
		try
		{
			const result = await getTicketPreview(savedTypeId, controller.signal);
			if (previewRequest.current == controller && initializedFor.current == savedTypeId) preview.set(result);
		}
		catch
		{
			if (previewRequest.current == controller && initializedFor.current == savedTypeId)
				preview.set({ image: null, warnings: ["Макет сохранён. Не удалось получить проверочный билет; сохраните макет ещё раз, чтобы повторить проверку."] });
		}
		finally
		{
			window.clearTimeout(timeout);
			if (previewRequest.current == controller)
			{
				previewRequest.current = null;
				previewLoading.setF();
			}
		}
	}

	async function save()
	{
		if (savingRef.current || !ttype.isSuccess || initializedFor.current != typeId) return;
		savingRef.current = true;
		saving.setT();
		saveError.setNull();
		try
		{
			const data = await editor.getData(`ticket_${typeId}`, eventId);
			await mutation.mutateAsync(data);
			void showPreview(typeId);
		}
		catch (error) { saveError.set(error); }
		finally
		{
			savingRef.current = false;
			saving.setF();
		}
	}

	useEffect(() =>
	{
		return () =>
		{
			initializedFor.current = null;
			previewRequest.current?.abort();
			previewRequest.current = null;
		};
	}, [editor]);

	useEffect(() =>
	{
		const setImageSelection = imageSelection.set;
		const setIsNewImage = isNewImage.set;
		const clearSaveError = saveError.setNull;
		const clearPreview = preview.setNull;
		const stopPreviewLoading = previewLoading.setF;
		if (!open)
		{
			previewRequest.current?.abort();
			previewRequest.current = null;
			clearPreview();
			stopPreviewLoading();
			initializedFor.current = null;
			reset();
			clearSaveError();
			setImageSelection(false);
			setIsNewImage(false);
			editor.reset();
		}
		else if (ttype.data && initializedFor.current != typeId)
		{
			previewRequest.current?.abort();
			previewRequest.current = null;
			clearPreview();
			stopPreviewLoading();
			editor.setData(ttype.data.imageId, structuredClone(ttype.data.pattern));
			setImageSelection(ttype.data.imageId == null);
			setIsNewImage(false);
			clearSaveError();
			initializedFor.current = typeId;
		}
	}, [open, typeId, ttype.data, editor, reset, imageSelection.set, isNewImage.set, saveError.setNull, preview.setNull, previewLoading.setF]);

	useEffect(() =>
	{
		if (refCanvas.current)
			editor.setCanvas(refCanvas.current);
	}, [editor]);

	const imagePicker = <label className={styles.imagePicker}>
		<span>Изображение макета</span>
		<input aria-label="Изображение макета" type="file" disabled={saving.v || !ttype.isSuccess} onChange={e =>
		{
			if (e.target.files && e.target.files[0])
			{
				editor.setNewImage(e.target.files[0]);
				imageSelection.setF();
				isNewImage.setT();
			}
		}} accept="image/png, image/jpeg, image/gif" />
	</label>;

	return (
		<>
			<Popup open={open} close={tryClose} closeDisabled={saving.v} title="Редактор билета">
				{displayError(ttype)}
				{displayError(fonts)}
				{displayError({ isError: saveError.v != null, error: saveError.v })}
				{resourceError && <p className="danger-text" role="alert">{resourceError}</p>}
				{ttype.isLoading && <Spinner />}
				{fonts.isLoading && <Spinner />}
				{saving.v && <Spinner />}
				<div className={styles.root}>
					{needsImage && <div className={styles.imagePrompt}>
						<p>Загрузите фон билета, затем разместите QR-код и данные посетителя.</p>
						{imagePicker}
					</div>}
					<div className={`${styles.canvas} ${needsImage ? styles.emptyCanvas : ""}`}>
						<canvas ref={refCanvas} />
						<Inspector editor={editor} fonts={fonts.data || []} />
					</div>
					<div className={styles.panel}>
						<span>Разместить на билете:</span>
						<button className="button" onClick={() => editor.drawObject("qr")}>QR-код</button>
						<button className="button" onClick={() => editor.drawObject("code")}>Код</button>
						<button className="button" onClick={() => editor.drawObject("name")}>Имя посетителя</button>
						<button className="button" onClick={() => editor.drawObject("promo")}>Промокод</button>
						<button className="button" onClick={() => editor.drawObject("price")}>Цена</button>
						<span className={styles.br}></span>
						<button className="button button_icon" aria-label="Вписать макет в окно" onClick={() => editor.fitZoom()}><Icon icon="fit_screen" /></button>
						<button className="button" title="Масштаб 100%" onClick={() => editor.resetZoom()}>1:1</button>
					</div>
					<div className={styles.footer}>
						<div>
							{!needsImage && (imageSelection.v ? <>
								{!noImage && <button className="button" onClick={imageSelection.setF}>Отмена</button>}
								{imagePicker}
							</> : <>
								<button className="button" onClick={imageSelection.setT}>Изменить картинку</button>
								{isNewImage.v && !noImage && <button className="button" onClick={() =>
								{
									isNewImage.set(false);
									editor.setImage(ttype.data?.imageId ?? null);
								}}>Отменить изменение картинки</button>}
							</>)}
						</div>
						<div>
							<button className="button" onClick={tryClose} disabled={saving.v}>Отмена</button>
							<button className="button" onClick={save} disabled={saving.v || !ttype.isSuccess}>Сохранить</button>
						</div>
					</div>
				</div>
			</Popup>
			{open && (previewLoading.v || preview.v) && <Popup open close={closePreview} title="Проверочный билет">
				<div className={styles.preview}>
					<p>Макет сохранён. Проверьте данные и читаемость QR-кода на образце.</p>
					{previewLoading.v && <p role="status">Готовим проверочный билет…</p>}
					{preview.v && preview.v.warnings.length > 0 && <div className={styles.warnings} role="alert">
						<strong>Обратите внимание на оформление билета</strong>
						<ul>{preview.v.warnings.map((warning, index) => <li key={index}>{warning}</li>)}</ul>
					</div>}
					{preview.v?.image && <img src={preview.v.image} alt="Проверочный билет сохранённого макета" />}
					<div className={styles.preview__buttons}>
						<button className="button" onClick={closePreview}>Вернуться к редактированию</button>
						<button className="button" onClick={() => { closePreview(); tryClose?.(); }} disabled={saving.v}>Закрыть</button>
					</div>
				</div>
			</Popup>}
		</>
	);
}

export function useEditor(viewMode = false)
{
	const fonts = useFonts();
	const fontTypes = useMemo<FontTypes | null>(() =>
	{
		if (!fonts.data) return null;
		const types: FontTypes = {};
		for (const font of fonts.data)
			types[font.id] = font.type;
		return types;
	}, [fonts.data]);

	const refEditor = useRef<TicketEditor | null>(null);
	if (!refEditor.current)
		refEditor.current = new TicketEditor(viewMode);
	const editor = refEditor.current;

	useEffect(() =>
	{
		editor.init();
		return () => editor.destroy();
	}, [editor]);

	useEffect(() =>
	{
		editor.setViewMode(viewMode);
	}, [editor, viewMode]);

	useEffect(() =>
	{
		editor.setFontTypes(fontTypes);
	}, [editor, fontTypes]);

	return editor;
}

interface EditTicketTypeFormProps extends PopupProps
{
	eventId: number,
	typeId: number,
}
