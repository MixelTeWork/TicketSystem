import type { Font } from "../api/fonts";

// Keep protected assets in this document only. QR codes and local uploads never enter these caches.
const backgrounds = new Map<number, { image: Promise<HTMLImageElement>, until: number }>();
const faces = new Map<string, FontFace>();
const refs = new WeakMap<FontFace, number>();
const fontTypes = { otf: "opentype", ttf: "truetype", woff: "woff", woff2: "woff2" };

export function clearTicketAssets()
{
	backgrounds.clear();
	faces.clear();
}

export function ticketBackground(id: number, load: (url: string) => Promise<HTMLImageElement>)
{
	const cached = backgrounds.get(id);
	if (cached && cached.until > Date.now()) return cached.image;
	backgrounds.delete(id);
	// Bound the number of decoded, potentially large backgrounds even during bulk viewing.
	if (backgrounds.size >= 4) backgrounds.delete(backgrounds.keys().next().value!);
	const image = load(`/api/img/${id}`);
	backgrounds.set(id, { image, until: Date.now() + 60_000 });
	void image.catch(() => { if (backgrounds.get(id)?.image === image) backgrounds.delete(id); });
	return image;
}

export function ticketFont(id: number, type: Font["type"])
{
	const key = `${id}:${type}`;
	let face = faces.get(key);
	if (!face || face.status == "error")
	{
		face = new FontFace(`font_${id}`, `url("/api/fonts/${id}") format("${fontTypes[type]}")`);
		if (faces.size >= 32) faces.delete(faces.keys().next().value!);
		faces.set(key, face);
	}
	return face;
}

export function attachFont(face: FontFace)
{
	if (!refs.has(face)) document.fonts.add(face);
	refs.set(face, (refs.get(face) ?? 0) + 1);
}

export function detachFont(face: FontFace)
{
	const count = refs.get(face);
	if (!count) return;
	if (count > 1) refs.set(face, count - 1);
	else
	{
		refs.delete(face);
		document.fonts.delete(face);
	}
}
