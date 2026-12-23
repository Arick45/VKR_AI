FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends openssh-client sshpass curl iputils-ping \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY app/requirements.txt /app/app/requirements.txt
RUN pip install --no-cache-dir -r /app/app/requirements.txt

COPY app/ /app/app/
COPY playbooks/ /app/playbooks/
COPY preseed/ /app/preseed/

CMD ["python", "-m", "app.worker"]
