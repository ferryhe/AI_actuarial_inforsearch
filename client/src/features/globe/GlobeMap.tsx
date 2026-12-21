import { useEffect, useId, useMemo, useRef, useState } from "react";
import { Minus, Plus, RotateCcw } from "lucide-react";
import { useTranslation } from "@/components/Layout";
import { IconButton } from "@/components/a11y/IconButton";
import {
  geoArea, geoCentroid, geoDistance, geoGraticule10, geoOrthographic, geoPath,
} from "../../../vendor/globe/projection";

type Point = [number, number];
type Polygon = Point[][];
type Country = {
  id: string;
  geometry: { type: "Polygon"; coordinates: Polygon } | { type: "MultiPolygon"; coordinates: Polygon[] };
};
export type GlobeCamera = { lon: number; lat: number; zoom: number };
type Markets = {
  statuses: ReadonlyMap<string, "open" | "preparing" | "suspended">;
  camera?: GlobeCamera;
  onMove: (camera: GlobeCamera) => void;
  onPreview: (code: string) => void;
};

const DEFAULT_CAMERA = { lon: -22, lat: 27, zoom: 1 };
const GRID = geoGraticule10();
const COLORS = ["var(--globe-land-0)", "var(--globe-land-1)", "var(--globe-land-10)", "var(--globe-land-50)"];
const MAP_BUTTON = "border border-[#abc6d0] bg-[#f8fcfd] hover:bg-[#d9edf2] disabled:text-[#577985] dark:border-transparent dark:bg-[#233a52] dark:hover:bg-[#34516d] dark:disabled:text-white";
const LOCATION_POINTS: Record<string, Point> = { HK: [114.17, 22.32] };
const TURNS = new Map<string, Point>([
  ["ArrowLeft", [-12, 0]], ["ArrowRight", [12, 0]], ["ArrowUp", [0, 12]], ["ArrowDown", [0, -12]],
]);

function normalizeCountry(feature: Country): Country {
  const id = feature.id === "NE-1159321335" ? "TW" : feature.id;
  const { geometry } = feature;
  if (geoArea(feature) < 2 * Math.PI) return { ...feature, id };
  const reverse = (polygon: Polygon) => polygon.map((ring) => [...ring].reverse());
  return {
    ...feature,
    id,
    geometry: geometry.type === "Polygon"
      ? { ...geometry, coordinates: reverse(geometry.coordinates) }
      : { ...geometry, coordinates: geometry.coordinates.map(reverse) },
  };
}

const clamp = (value: number, min: number, max: number) => Math.min(max, Math.max(min, value));

export default function GlobeMap({ counts, markets, selection, name, onSelect }: {
  selection: string;
  name: (code: string) => string;
  onSelect: (code: string) => void;
} & ({ counts: ReadonlyMap<string, number>; markets?: never } | { markets: Markets; counts?: never })) {
  const { t } = useTranslation();
  const gradient = useId();
  const help = useId();
  const [countries, setCountries] = useState<Country[]>([]);
  const [failed, setFailed] = useState(false);
  const [view, setView] = useState<{ selection: string; camera: GlobeCamera }>();
  const drag = useRef<{ id: number; x: number; y: number; base: GlobeCamera; code: string; moved: boolean } | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    fetch("/globe/country-boundaries.json", { signal: controller.signal })
      .then(async (response) => {
        if (!response.ok) throw new Error("Country boundaries unavailable");
        const data = await response.json() as { features: Country[] };
        if (!controller.signal.aborted) setCountries(data.features.map(normalizeCountry));
      })
      .catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, []);

  const points = useMemo(() => new Map([
    ...countries.map((country) => [country.id, geoCentroid(country)] as const),
    ...Object.entries(LOCATION_POINTS),
  ]), [countries]);

  const focus = markets && selection === "US" ? [-98, 39] : points.get(selection);
  const centered = focus ? { lon: focus[0], lat: focus[1], zoom: DEFAULT_CAMERA.zoom } : DEFAULT_CAMERA;
  const camera = markets ? markets.camera ?? centered : view?.selection === selection ? view.camera : centered;

  function move(next: GlobeCamera) {
    if (markets) markets.onMove(next);
    else setView({ selection, camera: next });
  }

  const radius = 192 * camera.zoom;
  const geometry = useMemo(() => {
    const projection = geoOrthographic().translate([300, 228]).scale(radius)
      .rotate([-camera.lon, -camera.lat]).clipAngle(90).precision(0.65);
    const path = geoPath(projection).digits(1);
    return { projection, grid: path(GRID), paths: countries.map((country) => path(country)) };
  }, [camera.lon, camera.lat, countries, radius]);

  const markers = [...(markets?.statuses.keys() ?? counts?.keys() ?? [])].flatMap((code) => {
    const point: Point | undefined = markets && code === "US" ? [-98, 39] : points.get(code);
    if (!point || geoDistance([camera.lon, camera.lat], point) >= Math.PI / 2 - 0.05) return [];
    return [{ code, point: geometry.projection(point) }];
  });
  const legend = markets ? [t("reg_prod.open"), t("reg_prod.unavailable")] : ["0", "1–9", "10–49", "50+"];
  const legendColors = markets ? [COLORS[3], COLORS[0]] : COLORS;

  function tooltip(code: string) {
    const status = markets?.statuses.get(code);
    return `${name(code)} · ${status ? t(`reg_prod.${status}`) : counts?.get(code)}`;
  }

  function pointerPreview(code: string, pointerType: string) {
    if (pointerType === "mouse" && !drag.current) markets?.onPreview(code);
  }

  function zoom(amount: number) {
    move({ ...camera, zoom: clamp(camera.zoom + amount, 0.8, 2.2) });
  }

  if (failed) {
    return <p className="p-5 text-sm text-muted-foreground" role="status">{t(markets ? "reg_prod.map_error" : "globe.map_error")}</p>;
  }

  return (
    <div className="coverage-globe">
      <div className="relative isolate overflow-hidden rounded-t-xl [background:var(--globe-stage)]">
        <svg
          className="mx-auto block aspect-[5/4] w-full max-w-[650px] cursor-grab touch-none active:cursor-grabbing sm:aspect-[600/456]"
          aria-label={t("globe.map")}
          aria-describedby={help}
          data-testid="global-coverage-map"
          role="img"
          tabIndex={0}
          viewBox="0 0 600 456"
          onPointerDown={(event) => {
            if (!event.isPrimary || event.button !== 0) return;
            const code = (event.target as SVGElement).closest("[data-location]")?.getAttribute("data-location") || "";
            drag.current = { id: event.pointerId, x: event.clientX, y: event.clientY, base: camera, code, moved: false };
            markets?.onPreview("");
            event.currentTarget.setPointerCapture(event.pointerId);
          }}
          onPointerMove={(event) => {
            const start = drag.current;
            if (!start || event.pointerId !== start.id) return;
            const dx = event.clientX - start.x;
            const dy = event.clientY - start.y;
            if (!start.moved && Math.hypot(dx, dy) < 5) return;
            start.moved = true;
            const step = 0.44 / start.base.zoom;
            move({ ...start.base, lon: start.base.lon - dx * step, lat: clamp(start.base.lat + dy * step, -85, 85) });
          }}
          onPointerUp={(event) => {
            const start = drag.current;
            if (start?.id !== event.pointerId) return;
            drag.current = null;
            if (!start.moved && start.code) onSelect(start.code);
          }}
          onLostPointerCapture={() => { drag.current = null; }}
          onKeyDown={(event) => {
            const turn = TURNS.get(event.key);
            if (turn) {
              move({ ...camera, lon: camera.lon + turn[0], lat: clamp(camera.lat + turn[1], -85, 85) });
            } else if (event.key === "+" || event.key === "=") zoom(0.2);
            else if (event.key === "-") zoom(-0.2);
            else if (event.key === "Home") move(markets ? centered : DEFAULT_CAMERA);
            else if (event.key === "Enter" && markets?.statuses.has(selection)) onSelect(selection);
            else return;
            event.preventDefault();
          }}
        >
          <defs>
            <radialGradient id={gradient} cx="35%" cy="28%" r="74%">
              <stop offset="0%" stopColor="var(--globe-ocean-start)" />
              <stop offset="65%" stopColor="var(--globe-ocean-middle)" />
              <stop offset="100%" stopColor="var(--globe-ocean-end)" />
            </radialGradient>
          </defs>
          <circle cx="300" cy="228" r={radius + 12} fill="none" stroke="var(--globe-orbit)" opacity=".5" />
          <circle cx="300" cy="228" r={radius} fill={`url(#${gradient})`} stroke="var(--globe-ocean-border)" />
          <path d={geometry.grid || undefined} fill="none" stroke="var(--globe-grid)" strokeOpacity=".34" strokeWidth=".65" />
          {countries.map((country, index) => {
            const count = counts?.get(country.id) || 0;
            const status = markets?.statuses.get(country.id);
            const selectable = !!(status || count);
            const active = selection === country.id;
            const fill = COLORS[markets ? (status === "open" ? 3 : 0) : count === 0 ? 0 : count < 10 ? 1 : count < 50 ? 2 : 3];
            return (
              <path key={country.id} d={geometry.paths[index] || undefined} fill={fill}
                stroke={active ? "var(--globe-selected-border)" : "var(--globe-land-border)"} strokeWidth={active ? 1.8 : 0.75}
                className={selectable ? "cursor-pointer hover:brightness-95 dark:hover:brightness-125" : undefined}
                data-location={selectable ? country.id : undefined}
                onPointerEnter={(event) => pointerPreview(status === "open" ? country.id : "", event.pointerType)}
                onPointerLeave={(event) => pointerPreview("", event.pointerType)}>
                {selectable && <title>{tooltip(country.id)}</title>}
              </path>
            );
          })}
          {markers.map(({ code, point: [x, y] }) => (
            <g key={code} transform={`translate(${x} ${y})`} data-location={code} className="cursor-pointer"
              onPointerEnter={(event) => pointerPreview(markets?.statuses.get(code) === "open" ? code : "", event.pointerType)}
              onPointerLeave={(event) => pointerPreview("", event.pointerType)}>
              <title>{tooltip(code)}</title>
              <circle r="8" fill="transparent" />
              <circle r={selection === code ? 5.5 : 3.6} fill={markets && markets.statuses.get(code) !== "open" ? COLORS[0] : "#e8fff3"} stroke="#173343" strokeWidth="1.5" />
              {markets && selection === code && <text y="-17" textAnchor="middle" fontSize="14" fontWeight="700"
                paintOrder="stroke" stroke="#173343" strokeWidth="5" strokeLinejoin="round" fill="white">{name(code)}</text>}
            </g>
          ))}
        </svg>
        <div className="absolute right-3 top-3 flex flex-col gap-1 text-[#245066] dark:text-white">
          <IconButton label={t("globe.zoom_in")} onClick={() => zoom(0.2)} className={MAP_BUTTON} disabled={camera.zoom >= 2.2}><Plus className="size-4" /></IconButton>
          <IconButton label={t("globe.zoom_out")} onClick={() => zoom(-0.2)} className={MAP_BUTTON} disabled={camera.zoom <= 0.8}><Minus className="size-4" /></IconButton>
          <IconButton label={t("globe.reset_view")} onClick={() => move(markets ? centered : DEFAULT_CAMERA)} className={MAP_BUTTON}><RotateCcw className="size-4" /></IconButton>
        </div>
      </div>
      <div className="space-y-2 px-4 py-3 text-xs text-muted-foreground">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          {!markets && <span>{t("globe.legend")}</span>}
          {legend.map((label, index) => (
            <span key={label} className="inline-flex items-center gap-1">
              <span className="size-2.5 rounded-sm border border-border" style={{ backgroundColor: legendColors[index] }} />{label}
            </span>
          ))}
        </div>
        <p id={help}>{t(markets ? "reg_prod.map_help" : "globe.map_help")}</p>
        <a className="underline underline-offset-2" href="https://www.naturalearthdata.com/">Natural Earth</a>
      </div>
    </div>
  );
}
