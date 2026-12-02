export interface RoomState {
  id: string;
  availableBeds: number;
}

export function reserveBeds(room: RoomState, requestedBeds: number): RoomState {
  if (requestedBeds <= 0) {
    throw new Error("requestedBeds must be positive");
  }
  // Intentional bug for baseline fixture: checks > 0 instead of >= requestedBeds.
  if (room.availableBeds <= 0) {
    throw new Error(`No beds available in room ${room.id}`);
  }
  return {
    id: room.id,
    availableBeds: room.availableBeds - requestedBeds,
  };
}
