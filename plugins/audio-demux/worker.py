"""Split a raw A/V contract into independent read-only endpoint references."""

from converter.node_sdk import GenerationRetired, NodeWorker


class Worker(NodeWorker):
    """Publish one video output and one output per existing mono stream."""

    async def start(self):
        """Wait for the configured input without opening media or hardware."""
        self.outputs = []
        await self.context.set_state("waiting_source")

    async def on_contract(self, local_port_id, contract):
        """Replace output references when the upstream generation changes."""
        await self.close_outputs()
        if contract is None:
            await self.context.set_state("waiting_source")
            return
        if any(track["channels"] != 1 for track in contract["audio"]):
            status = self.context.status_snapshot()
            status.update(state="waiting_signal", metrics={})
            await self.context.publish_status(status, transition_message="Audio Demux очікує окремі моноканали в SHM.")
            return

        outputs = []
        if contract["video"] is not None:
            outputs.append(("video", contract["video"]["endpoint_id"]))
        outputs.extend((f"audio-{index:02d}", track["endpoint_id"])
                       for index, track in enumerate(contract["audio"], start=1))
        try:
            for port_id, endpoint_id in outputs:
                generation = self.context.create_shm_reference_generation(
                    port_id, {port_id: (local_port_id, contract, endpoint_id)})
                await generation.publish()
                self.outputs.append(generation)
        except GenerationRetired:
            await self.close_outputs()
            await self.context.set_state("waiting_source")
            return
        await self.context.set_state("running")

    async def close_outputs(self):
        """Withdraw this node's contracts without closing the source rings."""
        for generation in self.outputs:
            await generation.close()
        self.outputs.clear()

    async def stop(self):
        """Release the references owned by this instance."""
        await self.close_outputs()
