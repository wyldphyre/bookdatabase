FROM python:3.12-slim

WORKDIR /app

# The time zone "today" and times are in: release-day notifications, dates
# added and read, log timestamps. Set here so it comes with the image rather
# than depending on the compose file on the host being updated. The base image
# has the zone data, so any name works.
ENV TZ=Australia/Perth

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# The app runs as this user, not root (see docker-entrypoint.sh). The code is
# made readable by everyone: COPY keeps the build machine's file modes, and an
# owner-only file there would be unreadable to the app here.
RUN useradd --system --no-create-home --uid 10001 app \
    && chmod -R a+rX /app \
    && mkdir -p instance static/uploads \
    && chown -R app:app instance static/uploads

EXPOSE 5001

ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD ["gunicorn", "--bind", "0.0.0.0:5001", "--workers", "1", "--threads", "4", "--timeout", "120", "app:app"]
