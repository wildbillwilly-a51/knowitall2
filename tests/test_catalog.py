import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from _support import Clock, make_repository

from knowitall2 import catalog, review
from knowitall2.learning import catchup, cataloguer
from knowitall2.learning.extractor import ExtractionError
from knowitall2.learning.state import LearnerSettings, LearnerState, save_settings
from knowitall2.mcp_server import McpServer
from knowitall2.memory import Memory
from knowitall2.store import Store


class FakeEngine:
    """Answers each catalog step from scripted replies, keyed by which prompt it was given."""

    def __init__(self, *, during=None, **replies) -> None:
        self.replies = {name: list(values) for name, values in replies.items()}
        self.inputs: list[tuple[str, str]] = []
        self.last_usage = {"input_tokens": 100, "output_tokens": 10}
        self.during = during or {}  # what changes in the store while the model works on a step

    def run(self, text, *, schema, system_prompt):
        step = {cataloguer.FILE_PROMPT: "file", cataloguer.PROFILE_PROMPT: "profile",
                cataloguer.REVIEW_PROMPT: "review"}[system_prompt]
        self.inputs.append((step, text))
        if step in self.during:
            self.during.pop(step)()
        reply = self.replies.get(step, []).pop(0) if self.replies.get(step) else {step_key(step): []}
        if isinstance(reply, Exception):
            raise reply
        return reply


def step_key(step: str) -> str:
    return {"file": "notes", "profile": "systems", "review": "questions"}[step]


def note(record, headline, *, system_id="", name="", area="Other", kind="other", aliases=(), facet="about"):
    return {"id": record.id, "headline": headline, "system_id": system_id, "system_name": name, "system_area": area,
            "system_kind": kind, "system_aliases": list(aliases), "facet": facet}


class CatalogTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.environment = mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "home")})
        self.environment.start()
        self.project = make_repository(self.root / "homelab", "https://gitlab.example.com/me/homelab.git")
        self.store = Store.in_memory()
        self.clock = Clock("2026-09-28T12:00:00Z")
        self.memory = Memory(self.store, agent="codex", clock=self.clock)

    def tearDown(self) -> None:
        self.store.close()
        self.environment.stop()
        self.temporary.cleanup()

    def save(self, text, **options):
        return self.memory.remember(text, project_path=self.project, **options).record

    def run_catalog(self, engine, *, budget=10):
        return cataloguer.run_catalog(memory=Memory(self.store, agent="catalog", clock=self.clock), engine=engine,
                                      budget=budget)


class FilingTests(CatalogTestCase):
    def test_small_attached_filing_waits_without_using_the_call_for_profiling(self) -> None:
        record = self.save("The archive uses a separate inventory database.")
        engine = FakeEngine(file=[{"notes": [note(record, "Archive inventory database")]}])
        self.store.upsert_system(system_id="old", name="Existing system", area="Other", kind="other",
                                 aliases=[], now=self.clock())
        self.store.add_note(self.save("Existing system uses an hourly rotation.").id, headline="Rotation",
                            system_id="old", facet="other", written_by="user", now=self.clock())
        memory = Memory(self.store, agent="catalog", clock=self.clock)
        report = cataloguer.run_catalog(memory=memory, engine=engine, budget=2, origin="work",
                                        coalesce_filing=True)
        self.assertEqual((0, 1, []), (report.calls, report.deferred, engine.inputs))
        self.clock.value = "2026-09-28T12:29:59Z"
        self.assertIsNone(cataloguer.due_attached_filing(memory))
        self.clock.value = "2026-09-28T12:30:00Z"
        self.assertEqual("default", cataloguer.due_attached_filing(memory))
        report = cataloguer.run_catalog(memory=memory, engine=engine, budget=1, origin="work", file_only=True)
        self.assertEqual((1, 1), (report.calls, report.filed))
        self.assertEqual(["file"], [step for step, _ in engine.inputs])
        self.assertIsNone(cataloguer.due_attached_filing(memory))

    def test_full_attached_filing_batch_runs_immediately(self) -> None:
        records = [self.save(f"Inventory fixture device {i:02d} has a separate service port.")
                   for i in range(cataloguer.FILE_BATCH)]
        engine = FakeEngine(file=[{"notes": [note(record, "Inventory device") for record in records]}])
        report = cataloguer.run_catalog(memory=self.memory, engine=engine, budget=1, origin="work",
                                        coalesce_filing=True)
        self.assertEqual((1, cataloguer.FILE_BATCH), (report.calls, report.filed))
        self.assertIsNone(self.store.get_meta(cataloguer.ATTACHED_FILE_SINCE))

    def test_filing_keeps_bounds_conditions_and_authority_without_changing_memories(self):
        examples = [
            ("Atlas must not publish reports automatically.", "Atlas must publish reports automatically."),
            ("Atlas must publish reports automatically.", "Atlas must not publish reports automatically."),
            ("Atlas exports must contain no more than 32 files.", "Keep exports under 32 files."),
            ("Only offline labs may skip verification before deploying Atlas.", "All deployments require verification."),
            ("Atlas purge --dry-run previews deletion without removing anything.", "Always preview before deletion."),
            ("When Atlas fails with an expired cache, refresh it.", "Refresh Atlas for all failures."),
            ("Always ask me before deleting an Atlas snapshot.", "Deletion requires approval."),
            ("Atlas reports use UTC and live under /var/reports.", "Reports use UTC-based folders."),
            ("Atlas tests use sample data and require checksums.", "Atlas tests use toy data and require checksums."),
        ]
        rows = [self.save(source) for source, _ in examples]
        engine = FakeEngine(file=[{"notes": [note(row, proposed) for row, (_, proposed) in zip(rows, examples)]}])
        before = self.memory.recall("Atlas", project_path=self.project)
        self.run_catalog(engine, budget=1)
        self.assertEqual(before, self.memory.recall("Atlas", project_path=self.project))
        notes = self.store.notes_for([row.id for row in rows])
        for record in rows:
            self.assertEqual(record, self.store.get(record.id))
        for row in rows[:-1]:
            self.assertEqual(row.text, notes[row.id]["headline"])
        self.assertEqual(examples[-1][1], notes[rows[-1].id]["headline"])
        long = self.save("Verify all packages before sending them to the remote archive after an audit. " * 2
                         + "Only test builds are exempt.", subjects=["packages", "audit"])
        title = cataloguer._headline(long, "All packages need verification.")
        self.assertIn("packages", title)
        self.assertIn("full memory", title)
        self.assertLessEqual(len(title), cataloguer.HEADLINE_CHARACTERS)

    def test_memories_are_filed_under_systems_with_plain_headlines(self) -> None:
        address = self.save("vCenter vc01 is at 10.20.30.16 and manages two ESXi hosts.", source="observed")
        route = self.save("Use govc through jump01 for read-only vCenter inventory.")
        vault = self.save("Vaultwarden at https://vault.example.test holds homelab sign-ins.", source="user")
        stray = self.save("The office printer is on the second floor.")
        engine = FakeEngine(file=[{"notes": [
            note(address, "vCenter's address and the hosts it manages", name="vCenter", area="Servers and virtual machines",
                 kind="service", aliases=["vc01"], facet="where"),
            note(route, "Agents look at vCenter through another server", name="VMware vCenter", kind="service",
                 aliases=["vc01"], facet="access"),
            note(vault, "Vaultwarden keeps the homelab sign-ins", name="Vaultwarden", area="Accounts and sign-in",
                 kind="service", facet="signin"),
        ]}])
        report = self.run_catalog(engine)
        self.assertEqual((4, 2), (report.filed + 1, report.new_systems))
        systems = {system["name"]: system for system in self.store.systems_list()}
        self.assertEqual({"vCenter", "Vaultwarden"}, set(systems))
        self.assertIn("VMware vCenter", systems["vCenter"]["aliases"] + ["VMware vCenter"])
        notes = self.store.notes_for([address.id, route.id, stray.id])
        self.assertEqual(notes[address.id]["system_id"], notes[route.id]["system_id"])
        self.assertNotIn(stray.id, notes)  # left out of the answer: tried again in a later run
        self.assertEqual(1, self.store.count_unnoted())
        self.assertIn("[" + systems["vCenter"]["id"] + "] vCenter", engine.inputs[-1][1] if engine.inputs[-1][0] == "file"
                      else engine.inputs[1][1])

    def test_systems_get_a_summary_and_gaps_once_until_their_memories_change(self) -> None:
        address = self.save("vCenter vc01 is at 10.20.30.16.", source="observed")
        system_id = catalog.system_id_for("vCenter")
        engine = FakeEngine(
            file=[{"notes": [note(address, "Where vCenter is", name="vCenter", kind="service", facet="where")]}],
            profile=[{"systems": [{"id": system_id, "summary": "Runs your homelab virtual machines.",
                                   "gaps": ["Where the vCenter sign-in is kept"], "aliases": ["vc01"]}]}],
        )
        report = self.run_catalog(engine)
        self.assertEqual((1, 2), (report.profiled, report.calls))
        system = self.store.system(system_id)
        self.assertEqual(("Runs your homelab virtual machines.", ["Where the vCenter sign-in is kept"], ["vc01"]),
                         (system["summary"], system["gaps"], system["aliases"]))
        self.assertEqual(0, self.run_catalog(FakeEngine()).calls)

    def test_what_changed_while_the_model_filed_memories_is_kept(self) -> None:
        told = self.save("vCenter vc01 is at 10.20.30.16.", source="observed")
        forgotten = self.save("The old NAS is nas00 in the basement.")
        plain = self.save("The office printer is on the second floor.")
        system_id = catalog.system_id_for("vCenter")

        def meanwhile():
            # The user files one memory and forgets another while the model works.
            self.store.upsert_system(system_id=system_id, name="vCenter", area="Servers and virtual machines",
                                     kind="service", aliases=[], now=self.clock())
            self.store.set_note(told.id, headline="Where the user says vCenter is", system_id=system_id,
                                facet="where", written_by="user", now=self.clock())
            self.memory.forget(forgotten.id, by_user=True)

        engine = FakeEngine(file=[{"notes": [
            note(told, "Something else", facet="other"),
            note(forgotten, "The old NAS", name="NAS", kind="device", area="Storage and backups", facet="where"),
        ]}], during={"file": meanwhile})
        report = self.run_catalog(engine)
        notes = self.store.notes_for([told.id, forgotten.id, plain.id])
        self.assertEqual(("user", "where", system_id),
                         (notes[told.id]["written_by"], notes[told.id]["facet"], notes[told.id]["system_id"]))
        self.assertNotIn(forgotten.id, notes)
        self.assertNotIn(plain.id, notes)  # skipped by the model: tried again in a later run
        self.assertEqual(["vCenter"], [system["name"] for system in self.store.systems_list()])
        self.assertEqual((0, 0), (report.filed, report.new_systems))

    def test_the_budget_limits_calls_and_a_backend_problem_stops_the_pass(self) -> None:
        for number in range(30):
            self.save(f"Host server{number:02d} runs service number {number}.")
        report = self.run_catalog(FakeEngine(file=[{"notes": []}, {"notes": []}]), budget=1)
        self.assertEqual((1, 1, 30), (report.calls, report.deferred, self.store.count_unnoted()))
        blocked = self.run_catalog(FakeEngine(file=[ExtractionError("Not logged in", blocking=True)]))
        self.assertIn("Not logged in", blocked.blocked)

    def test_a_memory_left_out_of_answers_is_filed_as_general_only_after_a_few_runs(self) -> None:
        # Review 2026-10-04, U-M1: one empty or short answer filed the whole batch as general, for good.
        filed = self.save("vCenter vc01 is at 10.20.30.16.", source="observed")
        left = self.save("The office printer is on the second floor.")
        engine = FakeEngine(file=[{"notes": [note(filed, "Where vCenter is", name="vCenter", kind="service",
                                                  facet="where")]}])
        self.run_catalog(engine)
        self.assertEqual(1, [step for step, _ in engine.inputs].count("file"))  # not asked again in the same run
        self.assertNotIn(left.id, self.store.notes_for([left.id]))
        for runs in range(1, cataloguer.SKIPS_BEFORE_GENERAL):
            self.assertNotIn(left.id, self.store.notes_for([left.id]))
            self.run_catalog(FakeEngine(file=[{"notes": []}]))
        note_left = self.store.notes_for([left.id])[left.id]
        self.assertEqual((None, "other"), (note_left["system_id"], note_left["facet"]))
        self.assertEqual(0, self.store.count_unnoted())

    def test_a_new_system_left_out_of_an_answer_is_described_later(self) -> None:
        address = self.save("vCenter vc01 is at 10.20.30.16.", source="observed")
        system_id = catalog.system_id_for("vCenter")
        self.run_catalog(FakeEngine(
            file=[{"notes": [note(address, "Where vCenter is", name="vCenter", kind="service", facet="where")]}],
            profile=[{"systems": []}]))
        self.assertFalse(self.store.system(system_id)["profiled"])
        engine = FakeEngine(profile=[{"systems": [{"id": system_id, "summary": "Runs the virtual machines.",
                                                   "gaps": [], "aliases": []}]}])
        self.assertEqual(1, self.run_catalog(engine).profiled)
        self.assertEqual("Runs the virtual machines.", self.store.system(system_id)["summary"])

    def test_a_refused_filing_batch_is_tried_in_small_groups_and_never_holds_up_the_rest(self) -> None:
        # Review 2026-10-11, L-M6: the oldest memory without a note was one the model refused, and every run spent
        # its filing call on that same batch, so nothing was filed.
        refused = self.save("The access point join fails until the controller certificate is issued again.",
                            kind="lesson")
        others = [self.save(f"Host number {number} runs Debian 12 with unattended upgrades.") for number in range(30)]
        batches = []

        class Engine:
            def run(self, text, *, schema, system_prompt):
                if system_prompt != cataloguer.FILE_PROMPT:
                    return {step_key("profile" if system_prompt == cataloguer.PROFILE_PROMPT else "review"): []}
                ids = [line.split("]")[0][3:] for line in text.splitlines() if line.startswith("- [k-")]
                batches.append(len(ids))
                if refused.id in ids:
                    raise ExtractionError("the model refused: this session was flagged")
                return {"notes": [{"id": record_id, "headline": "A host", "system_id": "", "system_name": "",
                                   "system_area": "Other", "system_kind": "other", "system_aliases": [],
                                   "facet": "about"} for record_id in ids]}

        for _ in range(3):
            self.run_catalog(Engine(), budget=3)
        self.assertEqual(0, self.store.count_unnoted())
        self.assertEqual([25, 6, 5, 5, 5, 5, 5], batches)   # the refused, five at a time
        given_up = self.store.notes_for([refused.id])[refused.id]
        self.assertEqual((None, "other"), (given_up["system_id"], given_up["facet"]))
        self.assertEqual("A host", self.store.notes_for([others[-1].id])[others[-1].id]["headline"])

    def test_calls_count_toward_the_daily_budget(self) -> None:
        self.save("vCenter vc01 is at 10.20.30.16.")
        state = LearnerState(self.root / "state.json")
        cataloguer.run_catalog(memory=self.memory, engine=FakeEngine(file=[{"notes": []}]), budget=5, state=state)
        self.assertEqual(1, LearnerState(self.root / "state.json").calls_since(datetime(2026, 1, 1, tzinfo=timezone.utc)))


class ProfileTests(CatalogTestCase):
    def file(self, record, facet, system="vCenter", kind="service"):
        system_id = catalog.system_id_for(system)
        self.store.upsert_system(system_id=system_id, name=system, area="Servers and virtual machines", kind=kind,
                                 aliases=[], now=self.clock())
        self.store.set_note(record.id, headline=record.text[:40], system_id=system_id, facet=facet,
                            written_by="catalog", now=self.clock())
        return self.store.system(system_id)

    def test_a_profile_shows_what_is_known_missing_and_last_seen_working(self) -> None:
        self.file(self.save("vCenter is at 10.20.30.16.", source="observed"), "where")
        system = self.file(self.save("Agents use govc through jump01.", source="observed"), "access")
        now = datetime(2026, 9, 28, tzinfo=timezone.utc)
        shown = catalog.profile(self.store, system, now=now)
        self.assertEqual(["Where the sign-in is kept"], [item["label"] for item in shown["missing"]])
        self.assertEqual(("partial", "2026-09-28T12:00:00Z"), (shown["status"]["key"], shown["last_seen_working"]))
        self.file(self.save("The vCenter sign-in is in Vaultwarden item vcenter-admin.", source="user"), "signin")
        self.assertEqual("ready", catalog.profile(self.store, system, now=now)["status"]["key"])
        stale = datetime(2027, 6, 1, tzinfo=timezone.utc)
        self.assertEqual("partial", catalog.profile(self.store, system, now=stale)["status"]["key"])
        listed = catalog.overview(self.store, now=now)
        [area] = listed["areas"]
        self.assertEqual(("Servers and virtual machines", "vCenter", 3), (area["area"], area["systems"][0]["name"],
                                                                         area["systems"][0]["memories"]))

    def test_a_profile_changed_while_the_model_skipped_its_system_is_kept(self) -> None:
        system = self.file(self.save("vCenter is at 10.20.30.16.", source="observed"), "where")
        self.store.set_system_profile(system["id"], summary="Runs the lab's virtual machines.",
                                      gaps=["Its license key", "How to renew its certificate"], profiled="old",
                                      now=self.clock())

        def meanwhile():
            # The finder fills a gap while the model describes the system.
            self.store.set_system_gaps(system["id"], gaps=["Its license key"], now=self.clock())

        self.run_catalog(FakeEngine(profile=[{"systems": []}], during={"profile": meanwhile}))
        described = self.store.system(system["id"])
        self.assertEqual(("Runs the lab's virtual machines.", ["Its license key"]),
                         (described["summary"], described["gaps"]))
        # Marked as described all the same, so it is not sent again until its memories change.
        self.assertEqual(catalog.profile_fingerprint(self.store.system_records(system["id"])), described["profiled"])
        self.assertEqual(0, self.run_catalog(FakeEngine()).calls)

    def test_a_memory_filed_elsewhere_that_names_a_system_counts_in_its_profile(self) -> None:
        # 2026-10-05: the iDRAC addresses were filed under the homelab, so the iDRAC's profile said its address was
        # not known while a host's hardware was failing.
        idrac = self.file(self.save("Use the read-only iDRAC helper on the jump host as hermes."), "access",
                          system="Dell iDRAC", kind="device")
        self.store.upsert_system(system_id=idrac["id"], name="Dell iDRAC", area="Servers and virtual machines",
                                 kind="device", aliases=["iDRAC", "Redfish"], now=self.clock())
        addresses = self.save("Homelab iDRAC endpoints: vhost1-mgmt 10.20.30.19 (helper profile vhost1-mgmt).")
        self.file(addresses, "where", system="Homelab", kind="project")
        unrelated = self.save("The homelab printer is on the second floor.")
        self.file(unrelated, "where", system="Homelab", kind="project")
        in_a_path = self.save("Its notes are in the Homelab repository under docs/idrac/.")
        self.file(in_a_path, "about", system="Homelab", kind="project")
        before = catalog.profile_fingerprint(self.store.system_records(idrac["id"]))
        shown = catalog.profile(self.store, self.store.system(idrac["id"]))
        self.assertEqual([addresses.id], [item["id"] for item in shown["elsewhere"]])
        self.assertEqual(["Where the sign-in is kept"], [item["label"] for item in shown["missing"]])
        # The homelab is named by none of the iDRAC's memories, so nothing is listed the other way.
        homelab = self.store.system(catalog.system_id_for("Homelab"))
        self.assertEqual([], catalog.profile(self.store, homelab)["elsewhere"])

        # The iDRAC is described again, now with the memory that names it, and is not reported missing its address.
        engine = FakeEngine(profile=[{"systems": [{"id": idrac["id"], "summary": "Remote management of the Dell hosts.",
                                                   "gaps": [], "aliases": ["iDRAC", "Redfish"]}]}])
        self.run_catalog(engine)
        [profile_input] = [text for step, text in engine.inputs if step == "profile"]
        self.assertIn("Memories filed under something else that name it (1):", profile_input)
        self.assertIn("10.20.30.19", profile_input)
        described = self.store.system(idrac["id"])
        self.assertNotEqual(before, described["profiled"])
        again = FakeEngine()
        self.run_catalog(again)   # not again until something changes (the homelab, left out above, is)
        self.assertNotIn(idrac["id"], "".join(text for step, text in again.inputs if step == "profile"))
        self.file(self.save("Redfish on vhost1-mgmt needs TLS 1.2."), "lesson", system="Homelab", kind="project")
        later = FakeEngine()
        self.run_catalog(later)   # a new memory that names it: described again
        self.assertIn(idrac["id"], "".join(text for step, text in later.inputs if step == "profile"))

    def test_describing_a_system_corrects_its_aliases(self) -> None:
        # 2026-10-05: aliases could only be added, so "workstation" kept pointing every workstation to one computer.
        self.file(self.save("Saltbox is the media server.", source="observed"), "about", system="Saltbox", kind="server")
        vm = self.file(self.save("LAB-WIN10VM is at 10.20.30.28.", source="observed"), "where", system="LAB-WIN10VM",
                       kind="server")
        self.store.upsert_system(system_id=vm["id"], name="LAB-WIN10VM", area=vm["area"], kind="server",
                                 aliases=["workstation", "lab-win10vm"], now=self.clock())
        engine = FakeEngine(profile=[{"systems": [{"id": vm["id"], "summary": "The Windows VM agents run on.", "gaps": [],
                                                   "aliases": ["lab-win10vm", "10.20.30.28", "Saltbox", "LAB WIN10VM",
                                                               "homelab"]}]}])
        self.run_catalog(engine)
        [profile_input] = [text for step, text in engine.inputs if step == "profile" and vm["id"] in text]
        self.assertIn("Its aliases now: workstation, lab-win10vm", profile_input)
        # Replaced, not added to; another system's or a project's name, or its own in any spelling, is never an alias.
        self.assertEqual(["10.20.30.28"], self.store.system(vm["id"])["aliases"])

    def test_projects_have_no_readiness_and_the_user_can_fill_a_gap(self) -> None:
        system = self.file(self.save("Releases are cut from main.", kind="decision"), "decision", system="Homelab",
                           kind="project")
        self.assertEqual("Project", catalog.profile(self.store, system)["status"]["label"])
        vcenter = self.file(self.save("vCenter is at 10.20.30.16."), "where")
        result = catalog.tell(self.memory, vcenter, "signin", "The vCenter sign-in is in Vaultwarden item vcenter-admin.")
        self.assertEqual(("user_stated", ["vCenter"]), (result.record.verification, list(result.record.subjects)))
        self.assertEqual("signin", self.store.notes_for([result.record.id])[result.record.id]["facet"])


class CatalogGuardTests(CatalogTestCase):
    """The catalog guard (docs/source-identity-design.md): machines and the software on them stay apart, and
    software is never given a name or address that identifies a machine."""

    def add_machine(self, name, address, *, key="1", fqdn=True, site=""):
        from knowitall2.sources import identity

        now = self.clock()
        link, observation = "src-test", f"obs-test{key}"
        binding = identity.binding_id(link, "vms", key, 1)
        with self.store.transaction():
            data = {"fields": {"ip": address}, "kind": "server", **({"site": site} if site else {})}
            self.store.put_observation(observation_id=observation, source="http", origin=link, name=name,
                                       system_id=None, data=json.dumps(data), changed_at=now, seen_at=now)
            identity._upsert(self.store, "source_bindings", {
                "id": binding, "link_id": link, "record_set": "vms", "native_key": key, "generation": 1,
                "revision": "", "observation_id": observation, "system_id": None, "decision": None, "reason": "",
                "first_seen_at": now, "inactive_at": None, "updated_at": now})
            for kind, value in (("name", name), ("fqdn", f"{name}.example.test"), ("ip", address)):
                if kind == "fqdn" and not fqdn:
                    continue
                identity._upsert(self.store, "identifiers", {
                    "id": identity.identifier_id(binding, kind, value, ""), "binding_id": binding, "type": kind,
                    "value": value, "carried": "", "part": "", "first_seen_at": now, "suspended_at": None,
                    "gone_at": None, "updated_at": now})
        return binding

    def software(self, name="Frigate", aliases=("Frigate NVR",)):
        system_id = catalog.system_id_for(name)
        self.store.upsert_system(system_id=system_id, name=name, area="Home, cameras, and media", kind="software",
                                 aliases=list(aliases), now=self.clock())
        return system_id

    def test_a_machine_named_like_the_software_on_it_gets_its_own_system(self) -> None:
        frigate = self.software()
        record = self.save("The Frigate VM has 8 vCPUs and a passed-through GPU.", source="observed")
        engine = FakeEngine(file=[{"notes": [note(record, "The Frigate VM's hardware", name="Frigate",
                                                  area="Servers and virtual machines", kind="server",
                                                  aliases=["Frigate NVR", "nvr01"], facet="about")]}])
        report = self.run_catalog(engine)
        self.assertEqual(1, report.new_systems)
        filed = self.store.notes_for([record.id])[record.id]["system_id"]
        self.assertNotEqual(frigate, filed)
        self.assertEqual("server", self.store.system(filed)["kind"])
        self.assertEqual("software", self.store.system(frigate)["kind"])   # never replaced through its id
        self.assertEqual(["Frigate NVR"], self.store.system(frigate)["aliases"])

    def test_software_is_never_given_a_machines_name_or_address(self) -> None:
        self.add_machine("nvr01", "198.51.100.38")
        record = self.save("Frigate on nvr01 (198.51.100.38) records the cameras.", source="observed")
        later = self.save("Frigate keeps 14 days of recordings.", source="observed")
        engine = FakeEngine(file=[{"notes": [
            note(record, "Frigate records the cameras", name="Frigate", area="Home, cameras, and media",
                 kind="software", aliases=["nvr01", "NVR01.example.test", "198.51.100.38", "Frigate NVR"]),
            note(later, "Frigate keeps two weeks", name="Frigate", kind="software",
                 aliases=["nvr01.example.test", "2001:db8::38", "frigate-app"]),
        ]}])
        self.run_catalog(engine)
        [system] = [system for system in self.store.systems_list() if system["name"] == "Frigate"]
        self.assertEqual(["Frigate NVR", "frigate-app"], system["aliases"])
        self.assertTrue(catalog.machine_alias("nvr01.lan.example", catalog.machine_names(self.store)))
        self.assertFalse(catalog.machine_alias("frigate.example.test", catalog.machine_names(self.store)))

    def test_a_machine_keeps_its_own_names_and_addresses(self) -> None:
        self.add_machine("nvr01", "198.51.100.38")
        record = self.save("nvr01 is at 198.51.100.38.", source="observed")
        engine = FakeEngine(file=[{"notes": [note(record, "Where nvr01 is", name="nvr01", kind="server",
                                                  aliases=["198.51.100.38", "nvr01.example.test"], facet="where")]}])
        self.run_catalog(engine)
        [system] = [system for system in self.store.systems_list() if system["name"] == "nvr01"]
        self.assertEqual(["198.51.100.38", "nvr01.example.test"], system["aliases"])

    def test_a_chosen_system_must_have_been_shown_and_still_exist(self) -> None:
        record = self.save("The cameras record to the NAS.", source="observed")
        other = self.save("The NAS has four disks.", source="observed")
        gone = self.software("Old NAS", aliases=())
        late = catalog.system_id_for("Late system")

        def meanwhile():
            self.store.connection.execute("DELETE FROM systems WHERE id = ?", (gone,))
            self.store.upsert_system(system_id=late, name="Late system", area="Other", kind="other", aliases=[],
                                     now=self.clock())

        engine = FakeEngine(file=[{"notes": [note(record, "Where the cameras record", system_id=gone),
                                             note(other, "The NAS disks", system_id=late)]}],
                            during={"file": meanwhile})
        self.run_catalog(engine)
        notes = self.store.notes_for([record.id, other.id])
        self.assertIsNone(notes[record.id]["system_id"])   # removed while the model worked
        self.assertIsNone(notes[other.id]["system_id"])    # never shown to it

    def test_aliases_that_point_to_two_systems_join_neither(self) -> None:
        first = self.software("Grafana", aliases=("dash",))
        second = self.software("Prometheus", aliases=("metrics",))
        record = self.save("The monitoring stack has dash and metrics.", source="observed")
        engine = FakeEngine(file=[{"notes": [note(record, "The monitoring stack", name="Monitoring stack",
                                                  kind="software", aliases=["dash", "metrics"])]}])
        self.run_catalog(engine)
        filed = self.store.notes_for([record.id])[record.id]["system_id"]
        self.assertNotIn(filed, (first, second))
        self.assertEqual("Monitoring stack", self.store.system(filed)["name"])

    def test_describing_software_keeps_an_old_machine_alias_but_adds_none_and_keeps_new_ones(self) -> None:
        self.add_machine("nvr01", "198.51.100.38")
        frigate = self.software(aliases=("nvr01", "Frigate NVR"))
        record = self.save("Frigate detects people.", source="observed")
        self.store.set_note(record.id, headline="Frigate detects people", system_id=frigate, facet="about",
                            written_by="catalog", now=self.clock())
        engine = FakeEngine(
            profile=[{"systems": [{"id": frigate, "summary": "Camera recorder.", "gaps": [],
                                   "aliases": ["nvr01", "198.51.100.38", "nvr01.example.test", "Frigate NVR"]}]}],
            during={"profile": lambda: self.store.upsert_system(
                system_id=frigate, name="Frigate", area="Home, cameras, and media", kind="software",
                aliases=["frigate-app"], now=self.clock())})
        self.run_catalog(engine)
        self.assertEqual(["nvr01", "Frigate NVR", "frigate-app"], self.store.system(frigate)["aliases"])

    def test_a_name_two_systems_share_files_under_neither(self) -> None:
        first = self.software("Grafana", aliases=("dash",))
        second = self.software("Prometheus", aliases=("dash",))
        record = self.save("dash shows the graphs.", source="observed")
        engine = FakeEngine(file=[{"notes": [note(record, "The dash", name="dash", kind="software")]}])
        self.run_catalog(engine)
        self.assertNotIn(self.store.notes_for([record.id])[record.id]["system_id"], (first, second))

    def test_a_machines_name_on_software_never_decides_where_a_memory_is_filed(self) -> None:
        self.add_machine("nvr01", "198.51.100.38")
        frigate = self.software(aliases=("nvr01", "Frigate NVR"))
        record = self.save("nvr01 has 32 GB of memory.", source="observed")
        engine = FakeEngine(file=[{"notes": [note(record, "nvr01's memory", name="Recorder", kind="software",
                                                  aliases=["nvr01"])]}])
        self.run_catalog(engine)
        self.assertNotEqual(frigate, self.store.notes_for([record.id])[record.id]["system_id"])
        [shown] = [text for step, text in engine.inputs if step == "file"]
        self.assertIn("Frigate (software, Home, cameras, and media); also called Frigate NVR\n", shown)

    def test_a_machine_named_by_its_host_name_is_filed_under_the_known_machine(self) -> None:
        from knowitall2.sources import resolve

        self.add_machine("nvr01", "198.51.100.38")
        known = catalog.system_id_for("nvr01")
        self.store.upsert_system(system_id=known, name="nvr01", area="Servers and virtual machines", kind="server",
                                 aliases=[], now=self.clock())
        resolve.forget_cached()
        record = self.save("nvr01.example.test has a GPU passed through.", source="observed")
        engine = FakeEngine(file=[{"notes": [note(record, "The GPU", name="nvr01.example.test", kind="server",
                                                  area="Servers and virtual machines")]}])
        report = self.run_catalog(engine)
        self.assertEqual((known, 0), (self.store.notes_for([record.id])[record.id]["system_id"], report.new_systems))

    def test_one_batch_naming_a_source_machine_two_ways_makes_one_system_in_either_order(self) -> None:
        from knowitall2.sources import resolve

        for fqdn, order in ((True, (0, 1)), (True, (1, 0)), (False, (0, 1)), (False, (1, 0))):
            with self.subTest(fqdn=fqdn, order=order):
                self.store.connection.execute("DELETE FROM identifiers")
                self.add_machine("nvr01", "198.51.100.38", fqdn=fqdn)   # without it, only its short name is known
                for system in self.store.systems_list():
                    self.store.connection.execute("DELETE FROM systems WHERE id = ?", (system["id"],))
                resolve.forget_cached()
                records = [self.save(f"nvr01 note {fqdn} {order} one.", source="observed"),
                           self.save(f"nvr01.example.test note {fqdn} {order} two.", source="observed")]
                proposals = [note(records[0], "nvr01", name="nvr01", kind="server"),
                             note(records[1], "nvr01 by host name", name="nvr01.example.test", kind="server")]
                self.run_catalog(FakeEngine(file=[{"notes": [proposals[index] for index in order]}]))
                filed = self.store.notes_for([record.id for record in records])
                self.assertEqual(1, len({filed[record.id]["system_id"] for record in records}))
                self.assertEqual(1, len(self.store.systems_list()))

    def test_a_short_name_never_files_a_machine_under_one_at_another_site(self) -> None:
        from knowitall2.sources import resolve

        self.add_machine("nvr01", "198.51.100.38", key="1", fqdn=False, site="Site A")
        known = catalog.system_id_for("nvr01")
        self.store.upsert_system(system_id=known, name="nvr01", area="Servers and virtual machines", kind="server",
                                 aliases=[], now=self.clock())
        self.add_machine("nvr01.b.test", "203.0.113.38", key="2", fqdn=False, site="Site B")
        resolve.forget_cached()
        self.assertIsNone(resolve.work(self.store).machine("obs-test2").system)   # the resolver keeps it apart
        for aliases in ([], ["nvr01"]):
            with self.subTest(aliases=aliases):
                self.store.connection.execute("DELETE FROM systems WHERE id != ?", (known,))
                record = self.save(f"nvr01.b.test is the recorder at site B {aliases}.", source="observed")
                self.run_catalog(FakeEngine(file=[{"notes": [note(record, "Site B's recorder", name="nvr01.b.test",
                                                                  kind="server", aliases=aliases)]}]))
                filed = self.store.notes_for([record.id])[record.id]["system_id"]
                self.assertNotEqual(known, filed)
                resolve.forget_cached()
                self.assertEqual(filed, resolve.work(self.store).machine("obs-test2").system["id"])

    def test_a_machine_is_never_confirmed_as_software(self) -> None:
        from knowitall2.sources import assertions, identity, resolve

        binding = self.add_machine("nvr01", "198.51.100.38")
        frigate = self.software()
        with self.assertRaises(assertions.AssertionError_):
            assertions.say(self.store, "same_as", binding, frigate, by="codex", now=self.clock())
        # One written before this check (or by an older computer) is not followed.
        with self.store.transaction():
            identity._upsert(self.store, "assertions", {
                "id": "as-legacy", "kind": "same_as", "subject": frigate, "object": binding, "by_whom": "codex",
                "reason": "", "evidence": "[]", "created_at": self.clock(), "withdrawn_at": None,
                "updated_at": self.clock()})
        resolve.forget_cached()
        machine = resolve.work(self.store).machine(binding)
        self.assertTrue(machine is None or machine.system is None or machine.system["id"] != frigate)


class QuestionFlowTests(CatalogTestCase):
    def setUp(self) -> None:
        super().setUp()
        save_settings(LearnerSettings(enabled=True))
        self.now = datetime.fromisoformat(self.clock().replace("Z", "+00:00"))

    def conflict(self, *, older_source="observed", older_kind="fact", newer_source="inferred",
                 newer_text="The Cisco access points were tested with a two-certificate chain without logs."):
        older = self.save("The Cisco access points reject the controller certificate at depth 0.", source=older_source,
                          kind=older_kind)
        newer = self.save(newer_text, source=newer_source)
        review.ask_conflict(self.memory, older, newer)
        [question] = self.store.open_questions(limit=5)
        return older, newer, question

    def decide(self, question, decision, *, certain, reason="The newer note records a later test.", plain=None):
        return {"questions": [{
            "id": question["id"], "decision": decision, "certain": certain, "reason": reason,
            "plain_question": plain or "Two notes about your Cisco access points disagree. Which is right?",
            "labels": [{"key": "use_new", "label": "The later test"}],
        }]}

    def test_a_clear_conflict_is_settled_without_anyone(self) -> None:
        older, newer, question = self.conflict(
            newer_source="observed", newer_text="The Cisco access points reject the controller certificate at depth 1.")
        self.assertEqual([], review.for_user(self.store, now=self.now))
        report = self.run_catalog(FakeEngine(review=[self.decide(question, "use_new", certain=True)]))
        self.assertEqual({"settled": 1}, dict(report.questions))
        self.assertEqual("superseded", self.store.get(older.id).status)
        [event] = self.store.events(kinds=["settle"])
        self.assertEqual(("KnowItAll2", "use_new"), (event["agent"], event["outcome"]))

    def test_the_review_never_settles_for_a_newer_memory_that_drops_what_the_older_says(self) -> None:
        # The newer side, worded on its own, does not say what the
        # older says besides the point they disagree on, so it goes to an agent, who can say the whole memory.
        older, newer, question = self.conflict(newer_source="observed")
        report = self.run_catalog(FakeEngine(review=[self.decide(question, "use_new", certain=True)]))
        self.assertEqual({"sent to an agent": 1}, dict(report.questions))
        self.assertEqual(("active", "active"), (self.store.get(older.id).status, self.store.get(newer.id).status))

    def test_the_review_never_settles_a_conflict_for_the_weaker_memory(self) -> None:
        # Review 2026-10-11, L-M5: an unverified memory that only claimed to be a later observation replaced an
        # observed one, on the model's word alone.
        older, newer, question = self.conflict()
        self.run_catalog(FakeEngine(review=[self.decide(question, "use_new", certain=True)]))
        self.assertEqual(("active", "active"), (self.store.get(older.id).status, self.store.get(newer.id).status))
        self.assertEqual("checking", review.stage(self.store, question["id"]))
        guess = self.save("The Cisco access points accept any controller certificate chain.")
        seen = self.save("The Cisco access points accept only the controller certificate signed by the lab CA.",
                         source="observed")
        review.ask_conflict(self.memory, guess, seen)
        about = next(item for item in self.store.open_questions(limit=5) if item["record_ids"][0] == guess.id)
        self.run_catalog(FakeEngine(review=[self.decide(about, "keep_mine", certain=True)]))
        self.assertEqual(("active", "active"), (self.store.get(guess.id).status, self.store.get(seen.id).status))
        self.assertEqual("checking", review.stage(self.store, about["id"]))

    def test_an_unclear_conflict_goes_to_the_next_agent_and_then_is_settled_by_it(self) -> None:
        # The newer memory says nothing the older does not, but the depth: keeping the older loses nothing.
        older, newer, question = self.conflict(
            newer_text="The Cisco access points reject the controller certificate at depth 1.")
        self.run_catalog(FakeEngine(review=[self.decide(question, "unsure", certain=False)]))
        self.assertEqual("checking", review.stage(self.store, question["id"]))
        [task] = self.store.tasks(kind="check")
        briefing = self.memory.briefing(project_path=self.project)
        self.assertIn(f"[{task['id']}] Two memories disagree", briefing)
        self.assertIn("optional", briefing)
        server = McpServer(memory_factory=lambda agent: self.memory, cwd=self.project)
        result = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "settle", "arguments": {
            "task": task["id"], "choice": "keep_mine", "what_you_saw": "syslog shows Verify Cert FAILED at 0 depth",
            "certain": True}}})["result"]
        self.assertFalse(result["isError"], result)
        self.assertEqual(("active", "retired"), (self.store.get(older.id).status, self.store.get(newer.id).status))
        self.assertEqual(0, self.store.count_open_questions())
        self.assertEqual("done", self.store.task(task["id"])["status"])

    def test_an_agent_that_cannot_tell_keeps_a_check_of_facts_open_with_its_note(self) -> None:
        # 2026-11-15: an unsure report handed a question about a system to the user, who cannot check it either.
        older, newer, question = self.conflict()
        self.run_catalog(FakeEngine(review=[self.decide(question, "unsure", certain=False)]))
        [task] = self.store.tasks(kind="check")
        reply = review.settle_task(Memory(self.store, agent="claude-code", clock=self.clock), task["id"],
                                   choice="keep_both", found="The logs from that test are gone.", certain=False)
        self.assertIn("the check stays open", reply)
        self.assertEqual(("checking", "open"), (review.stage(self.store, question["id"]),
                                                self.store.task(task["id"])["status"]))
        self.assertEqual([], review.for_user(self.store, now=self.now))
        [looking] = review.in_progress(self.store, now=self.now)
        self.assertIn("claude-code could not tell: The logs from that test are gone.", looking["findings"])
        self.assertNotIn("for the user", self.memory.briefing(project_path=self.project))

    def test_an_agent_that_cannot_tell_hands_the_users_word_to_the_user_in_plain_words(self) -> None:
        older, newer, question = self.conflict(older_source="user")
        self.run_catalog(FakeEngine(review=[self.decide(question, "use_new", certain=True)]))
        [task] = self.store.tasks(kind="check")
        review.settle_task(Memory(self.store, agent="claude-code", clock=self.clock), task["id"], choice="keep_both",
                           found="The logs from that test are gone.", certain=False)
        [waiting] = review.for_user(self.store, now=self.now)
        self.assertEqual("Two notes about your Cisco access points disagree. Which is right?", waiting["plain"])
        self.assertEqual("The later test", waiting["labels"][0]["label"])
        self.assertEqual("keep_both", waiting["not_sure"])
        self.assertIn("claude-code could not tell: The logs from that test are gone.", waiting["findings"])
        self.assertIn("1 question about this project's memories for the user",
                      self.memory.briefing(project_path=self.project))

    def test_what_the_user_wants_goes_to_the_user_and_their_word_on_a_system_to_an_agent(self) -> None:
        older, newer, question = self.conflict(older_source="user")
        self.run_catalog(FakeEngine(review=[self.decide(question, "use_new", certain=True)]))
        # KnowItAll2's own review never replaces the user's word; an agent's check of the system may.
        self.assertEqual("checking", review.stage(self.store, question["id"]))
        self.assertEqual("active", self.store.get(older.id).status)
        wanted = self.save("Deploy the access points only on weekends.", kind="note", source="user",
                           tags=["preference"])
        review.ask_conflict(self.memory, wanted, self.save("The access points can be deployed on any day.", kind="note"))
        about = next(item for item in self.store.open_questions(limit=5) if item["record_ids"][0] == wanted.id)
        self.run_catalog(FakeEngine(review=[self.decide(about, "use_new", certain=True)]))
        self.assertEqual("ask_user", review.stage(self.store, about["id"]))
        self.assertEqual("active", self.store.get(wanted.id).status)

    def test_a_possible_rule_from_before_0_10_5_is_kept_as_a_note_and_never_made_a_rule(self) -> None:
        # All 17 questions waiting for the user on 2026-10-11 were possible rules. 0.10.5 stopped asking them; one
        # asked before it is settled as a note at the next run, with no model call, and never reaches the user
        # (review 2026-10-11, D-M2).
        possible = []
        for text in ("Credentials are referenced from Vaultwarden, never stored.",
                     "Use the blue receipt template for the October trip report.",
                     "Never downgrade the camera controller mid-run."):
            possible.append(self.save(review.UNCONFIRMED_RULE_PREFIX + text, kind="note"))
            review.ask_rule(self.memory, possible[-1])
        engine = FakeEngine()
        report = self.run_catalog(engine)
        self.assertEqual({"closed unanswered": 3}, dict(report.questions))
        self.assertNotIn("review", [step for step, _ in engine.inputs])
        self.assertEqual([("active", "note")] * 3,
                         [(self.store.get(record.id).status, self.store.get(record.id).kind) for record in possible])
        self.assertEqual((0, []), (self.store.count_open_questions(), review.for_user(self.store, now=self.now)))

    def test_checks_nobody_does_are_settled_by_the_evidence_and_old_unreviewed_questions_reach_the_user(self) -> None:
        # 2026-10-13: of 20 checks handed to agents, none was done, and each went to the user in the end. What the
        # evidence settles (observed against unverified) no longer waits for anyone, when the memory it keeps
        # says all the other does but the detail they disagree on.
        older, newer, question = self.conflict(
            newer_text="The Cisco access points reject the controller certificate at depth 1.")
        self.run_catalog(FakeEngine(review=[self.decide(question, "unsure", certain=False)]))
        for _ in range(10):   # one chat's searches no longer use a check up (2026-11-15): only its age ends it
            self.memory.briefing(project_path=self.project)
        self.run_catalog(FakeEngine())
        self.assertEqual("open", self.store.question(question["id"])["status"])
        self.clock.value = "2026-10-06T12:00:00Z"
        self.run_catalog(FakeEngine())
        self.assertEqual("answered", self.store.question(question["id"])["status"])
        self.assertEqual(("active", "retired"), (self.store.get(older.id).status, self.store.get(newer.id).status))
        # Old and never reviewed: what the user said reaches the user; two guesses about a system wait for evidence.
        said = self.save("Backups run nightly at 02:00.", source="user")
        review.ask_conflict(self.memory, said, self.save("Backups run nightly at 04:00."))
        guessed = self.save("The NAS keeps 30 snapshots.")
        review.ask_conflict(self.memory, guessed, self.save("The NAS keeps 14 snapshots."))
        later = datetime(2026, 10, 15, tzinfo=timezone.utc)
        self.assertEqual([[said.id]], [item["record_ids"][:1] for item in review.for_user(self.store, now=later)])
        self.assertIn([guessed.id], [item["record_ids"][:1] for item in review.in_progress(self.store, now=later)])

    def test_questions_are_reviewed_even_when_filing_always_has_work(self) -> None:
        # From 2026-09-28 to 10-08 every run spent its two calls filing and describing, and the review never ran.
        older, newer, question = self.conflict(
            newer_source="observed", newer_text="The Cisco access points reject the controller certificate at depth 1.")
        engine = FakeEngine(review=[self.decide(question, "use_new", certain=True)])
        with mock.patch.object(cataloguer, "FILE_BATCH", 1):  # the two unfiled memories alone fill the budget
            report = self.run_catalog(engine, budget=2)
        self.assertEqual({"settled": 1}, dict(report.questions))
        self.assertEqual(["review", "file"], [step for step, _ in engine.inputs])

    def test_the_first_look_at_questions_never_takes_the_runs_last_call(self) -> None:
        # Review 2026-10-11, N-M9: with one call a run, the question review took it every time and nothing was filed.
        self.conflict()
        engine = FakeEngine()
        self.run_catalog(engine, budget=1)
        self.assertEqual(["file"], [step for step, _ in engine.inputs])

    def test_a_question_the_model_refuses_or_leaves_out_twice_goes_to_an_agent_or_the_user(self) -> None:
        # About a system it goes to an agent's check, as an unsure answer would; about what the user wants, to the
        # user (2026-11-15: before, both went to the user).
        older, newer, question = self.conflict()
        refusal = ExtractionError("the model declined to answer")
        engine = FakeEngine(review=[refusal, refusal])
        for _ in range(2):
            self.assertEqual("review", review.stage(self.store, question["id"]))
            self.run_catalog(engine, budget=3)
        self.assertEqual("checking", review.stage(self.store, question["id"]))
        self.assertEqual(1, len(self.store.tasks(question_id=question["id"])))
        self.assertEqual(["review", "file", "review", "file"], [step for step, _ in engine.inputs][:4])
        wanted = self.save("Run NAS backups only at night.", kind="note", source="user", tags=["preference"])
        review.ask_conflict(self.memory, wanted, self.save("NAS backups can run at any time.", kind="note"))
        about = next(item for item in self.store.open_questions(limit=5) if item["record_ids"][0] == wanted.id)
        for _ in range(2):
            self.assertEqual("review", review.stage(self.store, about["id"]))
            self.run_catalog(FakeEngine(review=[{"questions": []}]), budget=3)
        self.assertEqual("ask_user", review.stage(self.store, about["id"]))
        self.assertEqual("active", self.store.get(wanted.id).status)

    def test_a_memory_retired_while_the_model_looks_closes_the_question(self) -> None:
        # The review kept the memories it read before the call, and an unsure answer then
        # sent a question that no longer applied on to an agent or the user.
        older, newer, question = self.conflict()
        retire = lambda: self.store.retire(newer.id, reason="maintenance: temporary status", now=self.clock())
        engine = FakeEngine(review=[self.decide(question, "unsure", certain=False)], during={"review": retire})
        report = self.run_catalog(engine)
        self.assertEqual(("answered", "memories had already changed"),
                         (self.store.question(question["id"])["status"], self.store.question(question["id"])["answer"]))
        self.assertEqual([], self.store.tasks(question_id=question["id"]))
        self.assertEqual(1, report.questions["no longer needed"])
        self.assertNotIn("disputed", self.store.get(older.id).tags)

    def test_listed_questions_say_what_was_found_and_which_were_never_looked_into(self) -> None:
        older, newer, question = self.conflict(older_source="user", older_kind="note")
        self.run_catalog(FakeEngine(review=[self.decide(question, "use_new", certain=True)]))
        stale = self.save("Backups run nightly at 02:00.", source="user")
        review.ask_conflict(self.memory, stale, self.save("Backups run nightly at 04:00."))
        self.clock.value = "2026-10-05T12:00:00Z"
        listed = review.list_questions(self.memory)
        self.assertIn("KnowItAll2 looked: The newer note records a later test.", listed)
        self.assertEqual(1, listed.count("No one has looked into this one yet"))
        self.assertIn("look into each question yourself", listed)
        self.assertIn("recommend", listed)

    def test_without_learning_only_questions_about_the_users_word_go_straight_to_the_user(self) -> None:
        save_settings(LearnerSettings(enabled=False))
        _, _, about_facts = self.conflict()
        self.assertEqual("unresolved", review.stage(self.store, about_facts["id"]))
        said = self.save("The NAS is at 10.0.0.5.", source="user")
        review.ask_conflict(self.memory, said, self.save("The NAS is at 10.0.0.6."))
        about_word = next(item for item in self.store.open_questions(limit=5) if item["record_ids"][0] == said.id)
        self.assertEqual("ask_user", review.stage(self.store, about_word["id"]))


class FindOutTests(CatalogTestCase):
    def test_an_agent_is_asked_to_find_something_out_while_looking_at_that_system(self) -> None:
        address = self.save("vCenter vc01 is at 10.20.30.16.", source="observed")
        system_id = catalog.system_id_for("vCenter")
        self.store.upsert_system(system_id=system_id, name="vCenter", area="Servers and virtual machines",
                                 kind="service", aliases=[], now=self.clock())
        self.store.set_note(address.id, headline="Where vCenter is", system_id=system_id, facet="where",
                            written_by="catalog", now=self.clock())
        task_id = review.ask_to_find_out(Memory(self.store, agent="app", clock=self.clock), self.store.system(system_id),
                                         "signin", "Where the sign-in is kept")
        found = self.memory.recall("vcenter", project_path=self.project)
        self.assertIn(f"[{task_id}] KnowItAll2 does not know where the sign-in is kept for vCenter", found)
        answer = review.settle_task(self.memory, task_id, choice="found", certain=True,
                                    found="The vCenter sign-in is in Vaultwarden item vcenter-admin.")
        self.assertIn("Saved", answer)
        shown = catalog.profile(self.store, self.store.system(system_id))
        self.assertEqual([], shown["missing"][:0] + [item for item in shown["missing"] if item["facet"] == "signin"])
        self.assertEqual("done", self.store.task(task_id)["status"])

    def test_a_note_the_user_wrote_stays_when_an_agent_finds_the_same_thing(self) -> None:
        system_id = catalog.system_id_for("vCenter")
        self.store.upsert_system(system_id=system_id, name="vCenter", area="Servers and virtual machines",
                                 kind="service", aliases=[], now=self.clock())
        system = self.store.system(system_id)
        told = catalog.tell(self.memory, system, "other", "The vCenter sign-in is in Vaultwarden item vcenter-admin.")
        task_id = review.ask_to_find_out(Memory(self.store, agent="app", clock=self.clock), system, "signin",
                                         "Where the sign-in is kept")
        answer = review.settle_task(self.memory, task_id, choice="found", certain=True,
                                    found="The vCenter sign-in is in Vaultwarden item vcenter-admin.")
        self.assertIn(f"Saved [{told.record.id}]", answer)
        note = self.store.notes_for([told.record.id])[told.record.id]
        self.assertEqual(("other", "user"), (note["facet"], note["written_by"]))
        self.assertEqual("done", self.store.task(task_id)["status"])


class CatchUpTests(unittest.TestCase):
    def test_skipped_sessions_of_one_folder_are_marked_to_be_learned(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / "codex" / "sessions" / "2026" / "09" / "01"
            codex.mkdir(parents=True)
            logs = {}
            for name, folder in (("vcenter", root / "Homelab" / "projects" / "vcenter-lab"),
                                 ("homelab", root / "Homelab"), ("other", root / "Elsewhere")):
                session_id = f"01a0e45f-3ee3-7951-b9e3-6691dd0f0a6{len(logs)}"
                log = codex / f"rollout-2026-09-01T10-00-00-{session_id}.jsonl"
                meta = {"timestamp": "2026-09-01T10:00:00Z", "type": "session_meta",
                        "payload": {"id": session_id, "cwd": str(folder), "source": "vscode"}}
                log.write_text(json.dumps(meta) + "\n", encoding="utf-8")
                old = time.time() - 3600
                os.utime(log, (old, old))
                logs[name] = log
            environment = {"KNOWITALL2_HOME": str(root / "home"), "CODEX_HOME": str(root / "codex"),
                           "CLAUDE_CONFIG_DIR": str(root / "claude")}
            with mock.patch.dict(os.environ, environment):
                state = LearnerState()
                for log in logs.values():
                    state.entry(log).update({"offset": log.stat().st_size, "status": "baseline"})
                state.save()
                self.assertEqual(3, sum(group["sessions"] for group in catchup.groups()))
                self.assertEqual(2, catchup.estimate(str(root / "Homelab"))["sessions"])
                self.assertEqual(0, catchup.catch_up(str(root / "Homelab"), since="2099-01-01"))
                self.assertEqual(2, catchup.catch_up(str(root / "Homelab")))
                statuses = {name: LearnerState().entry(log)["status"] for name, log in logs.items()}
        self.assertEqual({"vcenter": "new", "homelab": "new", "other": "baseline"}, statuses)

    def test_a_set_aside_session_stays_set_aside_when_a_little_is_added_and_is_repaired_if_lost(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / "codex" / "sessions" / "2026" / "09" / "01"
            codex.mkdir(parents=True)
            logs = []
            for number in range(2):
                session_id = f"01a0e45f-3ee3-7951-b9e3-6691dd0f0a7{number}"
                log = codex / f"rollout-2026-09-01T10-00-0{number}-{session_id}.jsonl"
                meta = {"timestamp": "2026-09-01T10:00:00Z", "type": "session_meta",
                        "payload": {"id": session_id, "cwd": str(root / "Homelab"), "source": "vscode"}}
                log.write_text(json.dumps(meta) + "\n", encoding="utf-8")
                logs.append((log, session_id))
            environment = {"KNOWITALL2_HOME": str(root / "home"), "CODEX_HOME": str(root / "codex"),
                           "CLAUDE_CONFIG_DIR": str(root / "claude")}
            with mock.patch.dict(os.environ, environment):
                state = LearnerState()
                (first, _), (second, lost_id) = logs
                size = first.stat().st_size
                state.entry(first).update({"offset": size, "status": "baseline", "baseline_to": size})
                # As an older version left it: marked done by a run that learned nothing from it.
                state.entry(second).update({"offset": second.stat().st_size, "status": "done", "session_id": lost_id})
                state.entry(first).update({"status": "done", "session_id": "later-part-learned"})
                state.save()
                self.assertEqual(1, sum(group["sessions"] for group in catchup.groups()))
                store = Store.in_memory()
                try:
                    self.assertEqual(1, catchup.repair_once(store))
                    self.assertEqual(0, catchup.repair_once(store))  # once per installation
                finally:
                    store.close()
                self.assertEqual(2, sum(group["sessions"] for group in catchup.groups()))
                # Sessions that need no model call cost nothing, so a cap of 0 still takes them.
                self.assertEqual(2, catchup.catch_up(str(root / "Homelab"), max_calls=0))

    def test_catching_up_reads_only_the_set_aside_part_and_then_carries_on(self) -> None:
        # Review 2026-10-04, U-M3: the part a later run had already learned was sent to the model again.
        from knowitall2.learning.learner import learn
        from knowitall2.learning.state import LearnerSettings

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder = root / "work"
            folder.mkdir()
            logs = root / "claude" / "projects" / "C--work"
            logs.mkdir(parents=True)
            log = logs / "11111111-2222-3333-4444-555555555555.jsonl"

            def record(kind: str, text: str, at: str) -> str:
                message = {"role": kind, "content": text if kind == "user" else [{"type": "text", "text": text}]}
                return json.dumps({"type": kind, "message": message, "cwd": str(folder), "sessionId": log.stem,
                                   "timestamp": at}) + "\n"

            old = "".join(record("user", f"Old part {number}: the router is at 10.0.0.{number}",
                                 f"2026-08-01T10:{number:02d}:00Z")
                          + record("assistant", f"Noted, old {number}", f"2026-08-01T10:{number:02d}:30Z")
                          for number in range(5))
            new = "".join(record("user", f"New part {number}: DNS moved to 10.0.1.{number}",
                                 f"2026-09-20T10:{number:02d}:00Z")
                          + record("assistant", f"Noted, new {number}", f"2026-09-20T10:{number:02d}:30Z")
                          for number in range(5))
            log.write_bytes((old + new).encode("utf-8"))
            past = time.time() - 7200
            os.utime(log, (past, past))
            boundary, size = len(old.encode("utf-8")), log.stat().st_size
            environment = {"KNOWITALL2_HOME": str(root / "home"), "CODEX_HOME": str(root / "codex"),
                           "CLAUDE_CONFIG_DIR": str(root / "claude")}
            with mock.patch.dict(os.environ, environment):
                state = LearnerState()
                state.entry(log).update({"offset": size, "status": "done", "baseline_to": boundary,
                                         "session_id": log.stem})
                state.save()
                self.assertEqual(1, catchup.catch_up(str(folder)))
                extractor = FakeExtractorForCatchUp()
                # Closed here: left to the garbage collector, its ResourceWarning landed in a later test's stderr.
                store = Store.in_memory()
                self.addCleanup(store.close)
                learn(logs=[log], state=LearnerState(), settings=LearnerSettings(enabled=True),
                      memory_factory=lambda: Memory(store, agent="learner"), extractor=extractor, dry_run=False)
                sent = "".join(dossier.text for dossier in extractor.dossiers)
                self.assertIn("Old part 4", sent)
                self.assertNotIn("New part", sent)
                entry = LearnerState().entry(log)
        self.assertEqual((size, "done"), (entry["offset"], entry["status"]))
        self.assertNotIn("learn_to", entry)


class FakeExtractorForCatchUp:
    name = "fake"
    last_usage = None

    def __init__(self) -> None:
        self.dossiers = []

    def extract(self, dossier):
        self.dossiers.append(dossier)
        return []


if __name__ == "__main__":
    unittest.main()
