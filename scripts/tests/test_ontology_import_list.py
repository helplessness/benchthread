from contextlib import closing

from tcode_agent.ontology_core.intake import DraftIntake


def test_import_list_returns_source_name_without_changing_job_identity(tmp_path):
    with closing(DraftIntake(tmp_path, workspace_id="fixture")) as intake:
        with intake.db:
            for job in ("with-source", "without-source"):
                intake.db.execute("INSERT INTO job(id,payload_hash,config,state) VALUES(?,?,'{}','queued')", (job, job))
            intake.db.execute("INSERT INTO item(id,job_id,name,state) VALUES('item','with-source','观察记录.txt','queued')")
        assert {row["id"]: row["source_name"] for row in intake.list_jobs()} == {
            "with-source": "观察记录.txt", "without-source": None,
        }
