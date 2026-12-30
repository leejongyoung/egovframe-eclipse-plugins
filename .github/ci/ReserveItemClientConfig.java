package org.egovframe.cloud.reservechecksevice.config;

import java.util.List;
import org.egovframe.cloud.reservechecksevice.client.ReserveItemServiceClient;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.http.HttpHeaders;
import org.springframework.web.filter.reactive.ServerWebExchangeContextFilter;
import reactivefeign.client.ReactiveHttpRequestInterceptor;
import reactor.core.publisher.Mono;

@Configuration(proxyBeanMethods = false)
class ReserveItemClientConfig {
    @Bean
    ServerWebExchangeContextFilter exchangeContextFilter() {
        return new ServerWebExchangeContextFilter();
    }

    @Bean
    ReactiveHttpRequestInterceptor inventoryAuthorization() {
        return request -> {
            if (request.target().type() != ReserveItemServiceClient.class) {
                return Mono.just(request);
            }
            return Mono.deferContextual(context -> {
                ServerWebExchangeContextFilter.getExchange(context)
                        .map(exchange -> exchange.getRequest().getHeaders().getFirst(HttpHeaders.AUTHORIZATION))
                        .ifPresent(value -> request.headers().put(HttpHeaders.AUTHORIZATION, List.of(value)));
                return Mono.just(request);
            });
        };
    }
}
