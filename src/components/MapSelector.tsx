'use client';

import 'leaflet/dist/leaflet.css';
import React, { useState, useEffect, useRef } from 'react';
import {
  MapContainer,
  TileLayer,
  Marker,
  Rectangle,
  CircleMarker,
  useMapEvents,
  useMap,
} from 'react-leaflet';
import L, { LatLngBoundsExpression } from 'leaflet';
import { Coordinates, Region } from '@/types';

// Apple Maps-style red pin using inline SVG
function createPinIcon(): L.DivIcon {
  return L.divIcon({
    className: '',
    html: `<svg width="30" height="42" viewBox="0 0 30 42" xmlns="http://www.w3.org/2000/svg">
      <defs>
        <filter id="pin-shadow" x="-30%" y="-10%" width="160%" height="160%">
          <feDropShadow dx="0" dy="3" stdDeviation="3" flood-color="rgba(0,0,0,0.45)"/>
        </filter>
      </defs>
      <path d="M15 1C7.268 1 1 7.268 1 15c0 11.25 14 26 14 26S29 26.25 29 15C29 7.268 22.732 1 15 1z"
        fill="#FF3B30" filter="url(#pin-shadow)" stroke="white" stroke-width="1.5"/>
      <circle cx="15" cy="15" r="6" fill="white"/>
      <circle cx="15" cy="15" r="3" fill="#FF3B30"/>
    </svg>`,
    iconSize: [30, 42],
    iconAnchor: [15, 42],
  });
}

interface MapSelectorProps {
  onCoordinateSelect: (coords: Coordinates) => void;
  selectedCoordinates: Coordinates | null;
  onRegionSelect: (region: Region, center: Coordinates) => void;
  onStatus: (message: string) => void;
  initialCenter: Coordinates | null;
  selectedRegion?: Region | null;
  selectionMode: 'point' | 'region';
}

// Handles all map click/mousemove events for both modes
function MapInteraction({
  selectionMode,
  onCoordinateSelect,
  onRegionSelect,
  onStatus,
  setDraftBounds,
  firstCorner,
  setFirstCorner,
}: {
  selectionMode: 'point' | 'region';
  onCoordinateSelect: (c: Coordinates) => void;
  onRegionSelect: MapSelectorProps['onRegionSelect'];
  onStatus: MapSelectorProps['onStatus'];
  setDraftBounds: (b: LatLngBoundsExpression | null) => void;
  firstCorner: L.LatLng | null;
  setFirstCorner: (v: L.LatLng | null) => void;
}) {
  const map = useMapEvents({
    click(e) {
      if (Math.abs(e.latlng.lng) > 180 || Math.abs(e.latlng.lat) > 85.051129) {
        onStatus('Choose a location within the satellite map.');
        return;
      }
      if (selectionMode === 'point') {
        onCoordinateSelect({ lat: e.latlng.lat, lng: e.latlng.lng });
      } else {
        if (!firstCorner) {
          setFirstCorner(e.latlng);
          onStatus('First corner set. Choose the opposite corner.');
        } else {
          const b = L.latLngBounds(firstCorner, e.latlng);
          const region: Region = {
            north: b.getNorth(),
            south: b.getSouth(),
            east: b.getEast(),
            west: b.getWest(),
          };
          if (region.north === region.south || region.east === region.west) {
            onStatus('Choose an opposite corner with a different latitude and longitude.');
            return;
          }
          onRegionSelect(region, {
            lat: b.getCenter().lat,
            lng: b.getCenter().lng,
          });
          setFirstCorner(null);
          setDraftBounds(null);
        }
      }
    },
    mousemove(e) {
      if (selectionMode === 'region' && firstCorner) {
        const b = L.latLngBounds(firstCorner, e.latlng);
        setDraftBounds([
          [b.getSouth(), b.getWest()],
          [b.getNorth(), b.getEast()],
        ]);
      }
    },
  });

  useEffect(() => {
    const el = map.getContainer();
    if (selectionMode === 'region') {
      el.style.cursor = firstCorner ? 'crosshair' : 'cell';
    } else {
      el.style.cursor = '';
    }
    return () => {
      el.style.cursor = '';
    };
  }, [selectionMode, firstCorner, map]);

  // Reset on mode change
  useEffect(() => {
    setFirstCorner(null);
    setDraftBounds(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectionMode]);

  return null;
}

// Smooth fly-to animation when coordinates change
function FlyTo({ coords }: { coords: Coordinates | null }) {
  const map = useMap();
  const prevKey = useRef('');

  useEffect(() => {
    if (!coords) return;
    const key = `${coords.lat.toFixed(5)},${coords.lng.toFixed(5)}`;
    if (key === prevKey.current) return;
    prevKey.current = key;
    map.flyTo([coords.lat, coords.lng], Math.max(map.getZoom(), 13), {
      duration: 1.4,
      easeLinearity: 0.25,
    });
  }, [coords, map]);

  return null;
}

export default function MapSelector({
  onCoordinateSelect,
  selectedCoordinates,
  onRegionSelect,
  onStatus,
  selectedRegion,
  initialCenter,
  selectionMode,
}: MapSelectorProps) {
  const [pinIcon, setPinIcon] = useState<L.DivIcon | null>(null);
  const [firstCorner, setFirstCorner] = useState<L.LatLng | null>(null);
  const [draftBounds, setDraftBounds] = useState<LatLngBoundsExpression | null>(null);

  useEffect(() => {
    setPinIcon(createPinIcon());
  }, []);

  const regionBounds: LatLngBoundsExpression | null = selectedRegion
    ? [
        [selectedRegion.south, selectedRegion.west],
        [selectedRegion.north, selectedRegion.east],
      ]
    : null;

  return (
    <MapContainer
      {...(regionBounds
        ? { bounds: regionBounds }
        : { center: initialCenter ?? { lat: 30, lng: 15 }, zoom: initialCenter ? 13 : 3 })}
      maxBounds={[[-85.051129, -180], [85.051129, 180]]}
      scrollWheelZoom={false}
      style={{ width: '100%', height: '100%' }}
    >
      {/* ESRI World Imagery – satellite tiles, no API key required */}
      <TileLayer
        url="https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"
        attribution="Esri"
        noWrap
        maxZoom={19}
      />
      {/* Country/city label overlay */}
      <TileLayer
        url="https://services.arcgisonline.com/ArcGIS/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}"
        noWrap
        maxZoom={19}
        opacity={0.75}
      />

      <MapInteraction
        selectionMode={selectionMode}
        onCoordinateSelect={onCoordinateSelect}
        onRegionSelect={onRegionSelect}
        onStatus={onStatus}
        setDraftBounds={setDraftBounds}
        firstCorner={firstCorner}
        setFirstCorner={setFirstCorner}
      />

      {/* First corner indicator in region mode */}
      {firstCorner && (
        <CircleMarker
          interactive={false}
          center={firstCorner}
          radius={6}
          pathOptions={{ color: '#0A84FF', fillColor: '#0A84FF', fillOpacity: 1, weight: 2 }}
        />
      )}

      {/* Selected point marker */}
      {selectedCoordinates && pinIcon && (
        <Marker
          position={[selectedCoordinates.lat, selectedCoordinates.lng]}
          interactive={false}
          icon={pinIcon}
        />
      )}

      {/* Confirmed region */}
      {regionBounds && (
        <Rectangle
          interactive={false}
          bounds={regionBounds}
          pathOptions={{
            color: '#0A84FF',
            weight: 2,
            fillColor: '#0A84FF',
            fillOpacity: 0.15,
          }}
        />
      )}

      {/* Draft region (while drawing) */}
      {draftBounds && (
        <Rectangle
          interactive={false}
          bounds={draftBounds}
          pathOptions={{
            color: '#0A84FF',
            weight: 2,
            fillColor: '#0A84FF',
            fillOpacity: 0.08,
            dashArray: '8 5',
          }}
        />
      )}

      {!selectedRegion && <FlyTo coords={selectedCoordinates} />}
    </MapContainer>
  );
}
