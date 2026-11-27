"""공용 pytest 설정.

@pytest.mark.spec("스펙 항목") 값을 junit xml 의 <property name="spec"> 로 남긴다.
검증 리포트 스크립트(junit_to_md.py)가 이 값으로 스펙 항목 ↔ 테스트를 연결한다.
"""


def pytest_collection_modifyitems(items):
    for item in items:
        # 테스트에 붙은 spec 마커를 모두 찾아 user_properties 에 넣는다 → junit xml 에 기록됨
        for marker in item.iter_markers(name="spec"):
            if marker.args:
                item.user_properties.append(("spec", str(marker.args[0])))
