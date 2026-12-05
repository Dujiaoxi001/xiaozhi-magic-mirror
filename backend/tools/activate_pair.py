"""激活配对：取码后轮询 /activate，等待平台确认。

运行后先打印 CODE= 验证码，然后每 5 秒轮询一次；平台确认后返回 200 即成功。
"""
import asyncio
import json

from src.utils.config_manager import initialize_config

initialize_config()

from src.activation import ActivationService


async def main() -> None:
    svc = await ActivationService.create()
    res = await svc.initialize()
    print("INIT=" + json.dumps(res, ensure_ascii=False, default=str), flush=True)

    data = svc.get_activation_data()
    if not data:
        print("NO_ACTIVATION_NEEDED", flush=True)
        return

    print("CODE=" + str(data.get("code")), flush=True)
    print("CHALLENGE=" + str(data.get("challenge")), flush=True)

    ok = await svc.activate(data)
    print("ACTIVATION_OK" if ok else "ACTIVATION_FAIL", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
