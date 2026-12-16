import { expect, test, vi } from "vitest";
import { EditorInteraction } from "./interaction";
import { normalizePattern } from "./pattern";
import { resizeRect, type RectZone } from "./geometry";

test.each<[RectZone, number, number, boolean, number[]]>([
	[[-1, -1], 140, 140, true, [195, 195, 5, 5]],
	[[1, -1], 0, -40, true, [100, 60, 140, 140]],
	[[1, 1], 61, -60, true, [100, 100, 101, 101]],
	[[1, 1], 61, -62, true, [100, 100, 99, 99]],
	[[0, 1], 0, 40, true, [80, 100, 140, 140]],
	[[-1, 0], 20, 0, true, [120, 110, 80, 80]],
	[[-1, 0], 140, 0, false, [195, 100, 5, 100]],
	[[1, 1], 10, 30, false, [100, 100, 110, 130]],
])("resizing from %j preserves the anchor", (direction, dx, dy, square, [x, y, w, h]) =>
{
	expect(resizeRect({ x: 100, y: 100, w: 100, h: 100 }, direction, dx, dy, square)).toEqual({ x, y, w, h });
});

test("dragging a QR corner at double zoom keeps the opposite corner fixed", () =>
{
	const pattern = normalizePattern({ objects: [{ type: "qr", x: 100, y: 100, w: 100, h: 100 }] });
	const interaction = new EditorInteraction({ width: 500, height: 500 }, pattern, vi.fn(), vi.fn(), vi.fn(), false);
	interaction.setCanvasSize({ w: 1100, h: 1100 });
	interaction.fitToView();
	interaction.mouseDown(350, 350, 0);
	interaction.mouseUp(350, 350);
	interaction.mouseDown(450, 250, 0);
	interaction.mouseMove(450, 170);
	interaction.mouseUp(450, 170);
	expect(interaction.getSelectedObject()).toMatchObject({ x: 100, y: 60, w: 140, h: 140 });
});

test("selection, dragging, inspector edits and deletion preserve QR proportions", () =>
{
	const pattern = normalizePattern({ objects: [{ type: "qr", w: 100, h: 100 }] });
	const renderQr = vi.fn();
	const interaction = new EditorInteraction({ width: 1000, height: 500 }, pattern, renderQr, vi.fn(), vi.fn(), false);
	interaction.setCanvasSize({ w: 1000, h: 500 });
	interaction.mouseDown(10, 10, 0);
	interaction.mouseMove(30, 40);
	interaction.mouseUp(30, 40);
	expect(interaction.getSelectedObject()).toMatchObject({ x: 20, y: 30, w: 100, h: 100 });
	interaction.inspectorInput("w", 70);
	interaction.inspectorInput("c", "#ffffff");
	expect(interaction.getSelectedObject()).toMatchObject({ w: 70, h: 70, c: "#ffffff" });
	expect(renderQr).toHaveBeenCalledOnce();
	interaction.deleteSelectedObj();
	expect(pattern.objects[0]).toMatchObject({ w: 0, h: 0 });
	expect(interaction.getSelectedObject()).toBeNull();
});
