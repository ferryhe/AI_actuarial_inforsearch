type Coordinates = [number, number];

interface Projection {
  (point: Coordinates): Coordinates;
  translate(center: Coordinates): this;
  scale(radius: number): this;
  rotate(rotation: Coordinates): this;
  clipAngle(angle: number): this;
  precision(precision: number): this;
}

export function geoArea(feature: object): number;
export function geoCentroid(feature: object): Coordinates;
export function geoDistance(from: Coordinates, to: Coordinates): number;
export function geoGraticule10(): object;
export function geoOrthographic(): Projection;
export function geoPath(projection: Projection): {
  (feature: object): string | null;
  digits(precision: number): ReturnType<typeof geoPath>;
};
