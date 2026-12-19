"""测试调度器在离线关机后开机启动时的错过任务自动补跑 (Catch-up) 机制。"""
import time
from agent.scheduler import Scheduler, JobSpec


def test_cron_misfire_catchup_on_boot(tmp_path):
    fired = []
    sched = Scheduler(
        db_url=f"sqlite:///{tmp_path}/catchup_jobs.sqlite",
        on_fire=lambda jid, brief: fired.append((jid, brief)),
    )

    # 声明一个 cron 任务，默认 misfire_grace_time 应该为 None
    spec = JobSpec(
        job_id="test_nightly_catchup",
        kind="cron",
        brief="夜间深度蒸馏测试任务",
        trigger_args={"hour": 2, "minute": 0},
    )
    sched.add(spec)

    job = sched._sched.get_job("test_nightly_catchup")
    assert job is not None
    # 验证 cron 任务的 misfire_grace_time 自动设为 None，确保不会因夜间关机超时被丢弃
    assert job.misfire_grace_time is None
    assert job.coalesce is True

    sched.shutdown()
