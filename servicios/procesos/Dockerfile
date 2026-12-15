# Compila y prueba con Maven (no hace falta Java ni Maven en el equipo) y ejecuta sobre un JRE liviano.
FROM maven:3.10.0-eclipse-temurin-27 AS build
WORKDIR /src
COPY pom.xml .
RUN --mount=type=cache,target=/root/.m2 mvn -B -q dependency:go-offline
COPY src ./src
RUN --mount=type=cache,target=/root/.m2 mvn -B package

FROM eclipse-temurin:17.0.13_11-jre-alpine
RUN addgroup -S app && adduser -S app -G app \
 && mkdir -p /datos/documentos && chown app:app /datos/documentos
# El volumen "documentos" se crea con el dueño de esta carpeta (app): el servicio puede escribir sin ser root.
WORKDIR /app
COPY --from=build /src/target/app.jar app.jar
USER app
EXPOSE 8080
# DNS de Docker: si un contenedor se recrea con otra IP, Java no debe recordar la vieja más de 5 s.
ENV JAVA_OPTS="-XX:MaxRAMPercentage=75 -XX:+UseSerialGC -Dsun.net.inetaddr.ttl=5 -Dsun.net.inetaddr.negative.ttl=1"
ENTRYPOINT ["sh", "-c", "exec java $JAVA_OPTS -jar app.jar"]
