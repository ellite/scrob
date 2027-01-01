import { m } from "../paraglide/messages.js";
import { STREAMING_SERVICES, isStreamingService } from "./streaming-services";

// Filter-panel options for the Explore streaming filter. The service list and
// the URL parsing live in streaming-services.ts.
export function streamingProviderOptions(savedServices: string[]): { value: string; label: string }[] {
  const hasSaved = savedServices.some(isStreamingService);
  return [
    ...(hasSaved ? [{ value: "mine", label: m.filter_streaming_my_services() }] : []),
    ...STREAMING_SERVICES.map(({ id, name }) => ({ value: id, label: name })),
  ];
}

export function streamingOfferOptions(): { value: string; label: string }[] {
  return [
    { value: "flatrate", label: m.filter_offer_subscription() },
    { value: "free", label: m.filter_offer_free() },
    { value: "rent", label: m.filter_offer_rent() },
    { value: "buy", label: m.filter_offer_buy() },
  ];
}
