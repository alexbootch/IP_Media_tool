"""Combine a video ring and ordered mono rings into one read-only A/V contract."""

from converter.node_sdk import ConfigError, GenerationRetired, NodeWorker


class Worker(NodeWorker):
    """Publish SHM references once all selected inputs share the video's clock domain."""

    async def start(self):
        """Record the enabled audio inputs in the manifest's numbered order."""
        self.audio_ports = {port["id"]: port["name"] for port in self.context.ports
                            if port["direction"] == "input" and port["id"].startswith("audio-")}
        self.input_ports = {"video", *self.audio_ports}
        self.contracts = {}
        self.output = None
        await self.context.set_state("waiting_source")

    async def on_contract(self, local_port_id, contract):
        """Apply an input snapshot and replace the combined output when it is complete."""
        if local_port_id not in self.input_ports:
            return
        if contract is None:
            self.contracts.pop(local_port_id, None)
        else:
            self.contracts[local_port_id] = contract
        if len(self.contracts) < len(self.input_ports):
            await self.close_output()
            await self.context.set_state("waiting_source")
            return

        video_contract = self.contracts["video"]
        video = video_contract["video"]
        if video is None:
            await self.wait_for_signal("На вході «Відео» очікується відеосигнал.")
            return
        selections = {"video": ("video", video_contract, video["endpoint_id"])}
        for port_id, name in self.audio_ports.items():
            audio_contract = self.contracts[port_id]
            tracks = audio_contract["audio"]
            if len(tracks) != 1 or tracks[0]["channels"] != 1:
                await self.wait_for_signal(f"На вході {name} очікується один моноканал.")
                return
            if audio_contract["timing"] != video_contract["timing"]:
                await self.wait_for_signal(f"Вхід {name} і відео мають різні часові домени.")
                return
            selections[port_id] = (port_id, audio_contract, tracks[0]["endpoint_id"])

        try:
            generation = self.context.create_shm_reference_generation("out", selections)
            await generation.publish()
        except GenerationRetired:
            # The retired source can be a different input than the one being delivered here.
            await self.close_output()
            await self.context.set_state("waiting_source")
            return
        except ConfigError as error:
            if error.code != "unsupported_format":
                raise
            await self.wait_for_signal("Вибрані SHM-кільця перевищують підтримувані межі контракту.")
            return
        self.output = generation
        await self.context.set_state("running")

    async def wait_for_signal(self, message):
        """Withdraw stale references and report why the current inputs cannot be combined."""
        await self.close_output()
        status = self.context.status_snapshot()
        status.update(state="waiting_signal")
        await self.context.publish_status(status, transition_message=message)

    async def close_output(self):
        """Withdraw this node's output contract while leaving the original rings intact."""
        if self.output is not None:
            await self.output.close()
            self.output = None

    async def stop(self):
        """Release references and discard the last input snapshots."""
        await self.close_output()
        self.contracts.clear()
